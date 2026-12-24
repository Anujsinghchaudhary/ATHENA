"""Idempotent tool execution.

Every call gets the idempotency key ``<run_id>:<tool_call_id>``. The Postgres executor commits the tool's side
effect and its ledger row in one transaction, so after a crash the ledger says exactly whether the effect
happened. A replayed call returns the stored result instead of running the tool again.
"""

from __future__ import annotations

import logging
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from pydantic import ValidationError
from tenacity import (
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from athena.config import Settings
from athena.faults import hold_after_tool
from athena.models import ToolCall, canonical_json
from athena.tools.base import (
    SearchBackend,
    SideEffectStore,
    Tool,
    ToolContext,
    ToolError,
    TransientToolError,
)
from athena.tracing import get_tracer

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ToolOutcome:
    ok: bool
    result: dict[str, Any] | None = None
    error: str | None = None
    replayed: bool = False


def idempotency_key(run_id: str, call_id: str) -> str:
    return f"{run_id}:{call_id}"


class ToolExecutor(ABC):
    def __init__(self, *, search: SearchBackend, max_attempts: int) -> None:
        self.search = search
        self._max_attempts = max_attempts

    def execute(self, run_id: str, call: ToolCall, tool: Tool, owner: str | None = None) -> ToolOutcome:
        key = idempotency_key(run_id, call.id)
        with get_tracer().start_as_current_span(f"athena.tool.{tool.name}") as span:
            span.set_attribute("athena.tool.name", tool.name)
            span.set_attribute("athena.tool.call_id", call.id)
            span.set_attribute("athena.tool.side_effect", tool.side_effect)
            span.set_attribute("athena.tool.idempotency_key", key)
            try:
                # Validated again here (defense in depth): the node validated before approval.
                args = tool.args_model.model_validate(call.arguments)
            except ValidationError as exc:
                span.set_attribute("athena.tool.outcome", "invalid_arguments")
                return ToolOutcome(ok=False, error=f"invalid arguments: {exc.errors(include_url=False)}")
            retrying = Retrying(
                stop=stop_after_attempt(self._max_attempts),
                wait=wait_exponential_jitter(multiplier=0.5, max=5.0),
                retry=retry_if_exception_type((TransientToolError, psycopg.OperationalError)),
                reraise=True,
            )
            try:
                for attempt in retrying:
                    with attempt:
                        outcome = self._execute_once(run_id, key, call, tool, args, owner)
            except (TransientToolError, psycopg.OperationalError) as exc:
                span.set_attribute("athena.tool.outcome", "infrastructure_error")
                raise TransientToolError(f"{tool.name} failed after {self._max_attempts} attempts: {exc}") from exc
            span.set_attribute("athena.tool.replayed", outcome.replayed)
            span.set_attribute("athena.tool.outcome", "ok" if outcome.ok else "error")
            return outcome

    @abstractmethod
    def _execute_once(
        self, run_id: str, key: str, call: ToolCall, tool: Tool, args: Any, owner: str | None
    ) -> ToolOutcome: ...


class PostgresSideEffectStore:
    """Side-effect writes bound to the ledger transaction. ``idempotency_key`` is UNIQUE in both tables."""

    def __init__(self, conn: psycopg.Connection[Any], run_id: str, key: str) -> None:
        self._conn = conn
        self._run_id = run_id
        self._key = key

    def create_ticket(self, *, title: str, description: str, severity: str, service: str) -> dict[str, Any]:
        row = self._conn.execute(
            """
            INSERT INTO tickets (run_id, idempotency_key, title, description, severity, service)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id, severity, service
            """,
            (self._run_id, self._key, title, description, severity, service),
        ).fetchone()
        assert row is not None
        return {"ticket_key": f"ATH-{row['id']}", "severity": row["severity"], "service": row["service"]}

    def queue_notification(self, *, channel: str, message: str) -> dict[str, Any]:
        row = self._conn.execute(
            """
            INSERT INTO notifications (run_id, idempotency_key, channel, message)
            VALUES (%s, %s, %s, %s)
            RETURNING id, channel, status
            """,
            (self._run_id, self._key, channel, message),
        ).fetchone()
        assert row is not None
        return {"notification_id": row["id"], "channel": row["channel"], "status": row["status"]}


class PostgresToolExecutor(ToolExecutor):
    def __init__(self, *, pool: ConnectionPool, search: SearchBackend, settings: Settings) -> None:
        super().__init__(search=search, max_attempts=settings.tool_max_attempts)
        self._pool = pool
        self._settings = settings

    def _execute_once(
        self, run_id: str, key: str, call: ToolCall, tool: Tool, args: Any, owner: str | None
    ) -> ToolOutcome:
        timeout_ms = str(int(self._settings.tool_timeout_s * 1000))
        try:
            # Any exception rolls back the whole transaction: ledger row and side effect together.
            with self._pool.connection() as conn, conn.transaction():
                conn.execute("SELECT set_config('statement_timeout', %s, true)", (timeout_ms,))
                conn.execute(
                    """
                    INSERT INTO tool_executions (idempotency_key, run_id, tool_call_id, tool_name, arguments, status)
                    VALUES (%s, %s, %s, %s, %s, 'started')
                    ON CONFLICT (idempotency_key) DO NOTHING
                    """,
                    (key, run_id, call.id, tool.name, Jsonb(call.arguments)),
                )
                # Blocks while another transaction holds the row, so concurrent duplicates serialize here.
                row = conn.execute(
                    "SELECT status, result, tool_name, arguments FROM tool_executions "
                    "WHERE idempotency_key = %s FOR UPDATE",
                    (key,),
                ).fetchone()
                assert row is not None
                if row["tool_name"] != tool.name or canonical_json(row["arguments"]) != canonical_json(
                    call.arguments
                ):
                    raise ToolError(f"idempotency key {key} is already bound to a different call")
                if row["status"] == "succeeded":
                    conn.execute(
                        "UPDATE tool_executions SET replays = replays + 1 WHERE idempotency_key = %s", (key,)
                    )
                    return ToolOutcome(ok=True, result=row["result"], replayed=True)
                ctx = ToolContext(
                    run_id=run_id,
                    tool_call_id=call.id,
                    idempotency_key=key,
                    store=PostgresSideEffectStore(conn, run_id, key),
                    search=self.search,
                    owner=owner,
                )
                result = tool.run(args, ctx)
                conn.execute(
                    """
                    UPDATE tool_executions
                    SET status = 'succeeded', result = %s, executions = executions + 1, completed_at = now()
                    WHERE idempotency_key = %s
                    """,
                    (Jsonb(result), key),
                )
        except ToolError as exc:
            return ToolOutcome(ok=False, error=str(exc))
        # Committed. The checkpoint for this step has not been written yet.
        hold_after_tool(tool.name, self._settings)
        return ToolOutcome(ok=True, result=result, replayed=False)


class InMemorySideEffectStore:
    def __init__(self) -> None:
        self.tickets: list[dict[str, Any]] = []
        self.notifications: list[dict[str, Any]] = []

    def create_ticket(self, *, title: str, description: str, severity: str, service: str) -> dict[str, Any]:
        self.tickets.append({"title": title, "description": description, "severity": severity, "service": service})
        return {"ticket_key": f"ATH-{len(self.tickets)}", "severity": severity, "service": service}

    def queue_notification(self, *, channel: str, message: str) -> dict[str, Any]:
        self.notifications.append({"channel": channel, "message": message})
        return {"notification_id": len(self.notifications), "channel": channel, "status": "queued"}


class InMemoryToolExecutor(ToolExecutor):
    """Same contract as the Postgres executor, for unit tests and the provider parity test."""

    def __init__(self, *, search: SearchBackend, store: SideEffectStore | None = None) -> None:
        super().__init__(search=search, max_attempts=1)
        self.store: SideEffectStore = store or InMemorySideEffectStore()
        self.ledger: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def _execute_once(
        self, run_id: str, key: str, call: ToolCall, tool: Tool, args: Any, owner: str | None
    ) -> ToolOutcome:
        with self._lock:
            entry = self.ledger.get(key)
            if entry is not None:
                entry["replays"] += 1
                return ToolOutcome(ok=True, result=entry["result"], replayed=True)
            ctx = ToolContext(run_id=run_id, tool_call_id=call.id, idempotency_key=key, store=self.store,
                              search=self.search, owner=owner)
            try:
                result = tool.run(args, ctx)
            except ToolError as exc:
                return ToolOutcome(ok=False, error=str(exc))
            self.ledger[key] = {"tool": tool.name, "result": result, "executions": 1, "replays": 0}
            return ToolOutcome(ok=True, result=result)
