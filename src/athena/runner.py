"""Advances one run by one step of work. Idempotent: any number of deliveries converge on the same result."""

from __future__ import annotations

import logging
from typing import Any

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.errors import GraphRecursionError
from langgraph.types import Command

from athena.config import ProviderName, Settings
from athena.connections.store import ConnectionStore
from athena.db import create_pool, run_lock
from athena.graph import (
    GraphDeps,
    compile_graph,
    follow_up_input,
    initial_state,
    recursion_limit,
)
from athena.memory import ChromaMemory
from athena.providers import (
    LLMProvider,
    PermanentProviderError,
    TransientProviderError,
    build_provider,
    capabilities,
    refs,
)
from athena.providers.factory import build_connection_provider
from athena.repository import TERMINAL_STATUSES, Repository, image_ref
from athena.tools import PostgresToolExecutor, TransientToolError
from athena.tracing import get_tracer, run_context

log = logging.getLogger(__name__)
WORKER_ACTOR = "system:worker"


class RunBusy(Exception):
    """Another live worker holds the run's advisory lock."""


class RetryableRunError(Exception):
    """Transient infrastructure or provider failure; the task should be retried later."""


TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (
    TransientProviderError,
    TransientToolError,
    psycopg.OperationalError,
)


class Runtime:
    """Per-process resources: connection pool, checkpointer, compiled graph, providers."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.pool = create_pool(settings, min_size=1, max_size=6, name="athena-worker")
        self.repo = Repository(self.pool)
        self.connections = ConnectionStore(self.pool, settings)
        self.memory = ChromaMemory(settings)
        self.executor = PostgresToolExecutor(pool=self.pool, search=self.memory, settings=settings)
        self._providers: dict[str, LLMProvider] = {}
        deps = GraphDeps(
            settings=settings,
            provider_for=self.provider,
            executor=self.executor,
            memory=self.memory,
            audit=self.repo.audit,
            images=self.repo.attachment_data,
            vision_for=self.supports_vision,
        )
        self.graph = compile_graph(deps, PostgresSaver(self.pool))
        self.runner = RunAdvancer(self)

    def supports_vision(self, ref: str) -> bool:
        """Whether the model behind a run's model reference can view images."""
        parsed = refs.parse(ref)
        if isinstance(parsed, str):
            family = "openai_responses" if parsed == "openai" else "anthropic"
            return capabilities.supports_vision(family, parsed, provider_model(self.settings, parsed))  # type: ignore[arg-type]
        connection = self.connections.get(parsed.connection_id)
        if connection is None or not connection.get("family"):
            return False
        return capabilities.supports_vision(connection["family"], connection["preset"], parsed.model)

    def provider(self, ref: str, reasoning_effort: str | None = None) -> LLMProvider:
        """The provider for a run's model reference (see athena.providers.refs) and reasoning effort."""
        parsed = refs.parse(ref)
        effort_key = f"#{reasoning_effort}" if reasoning_effort else ""
        if isinstance(parsed, str):
            cache_key = f"{parsed}{effort_key}"
            if cache_key not in self._providers:
                self._providers[cache_key] = build_provider(parsed, self.settings,  # type: ignore[arg-type]
                                                            reasoning_effort=reasoning_effort)
            return self._providers[cache_key]
        found = self.connections.credentials(parsed.connection_id)
        if found is None:
            raise PermanentProviderError("the run's provider connection was removed")
        connection, api_key = found
        # Rebuilt when the connection changes (re-verified, new models), cached otherwise.
        cache_key = f"{ref}@{connection['updated_at']}{effort_key}"
        if cache_key not in self._providers:
            self._providers[cache_key] = build_connection_provider(connection, api_key, parsed.model, self.settings,
                                                                   reasoning_effort=reasoning_effort)
        return self._providers[cache_key]

    def close(self) -> None:
        self.pool.close()


class RunAdvancer:
    def __init__(self, runtime: Runtime) -> None:
        self.rt = runtime
        self.repo = runtime.repo
        self.graph = runtime.graph

    @staticmethod
    def task_key(run_id: str, trigger: str) -> str:
        return f"advance:{run_id}:{trigger}"

    def _config(self, run: dict[str, Any]) -> dict[str, Any]:
        return {"configurable": {"thread_id": str(run["id"])}, "recursion_limit": recursion_limit(run["max_steps"])}

    def advance(self, run_id: str, trigger: str) -> str:
        with run_context(run_id), get_tracer().start_as_current_span("athena.advance_run") as span:
            span.set_attribute("athena.trigger", trigger)
            with run_lock(self.rt.settings, run_id) as locked:
                if not locked:
                    span.set_attribute("athena.outcome", "busy")
                    raise RunBusy(run_id)
                outcome = self._advance_locked(run_id, trigger)
                span.set_attribute("athena.outcome", outcome)
                return outcome

    def _advance_locked(self, run_id: str, trigger: str) -> str:
        key = self.task_key(run_id, trigger)
        if self.repo.task_is_done(key):
            return "duplicate"
        run = self.repo.get_run(run_id)
        if run is None:
            log.warning("advance_run for unknown run %s", run_id)
            return "unknown_run"
        attempts = self.repo.task_started(key, run_id, "advance_run")
        if run["status"] in TERMINAL_STATUSES:
            self.repo.task_done(key, "already_terminal")
            return "already_terminal"

        config = self._config(run)
        snapshot = self.graph.get_state(config)
        decision: dict[str, Any] | None = None
        if not snapshot.values:
            provider_ref = (
                refs.connection_ref(str(run["connection_id"]), run["model"]) if run.get("connection_id") else run["provider"]
            )
            graph_input: Any = initial_state(
                run_id=run_id, task=run["task"], provider=provider_ref, max_steps=run["max_steps"],
                owner=run["created_by"], reasoning_effort=run.get("reasoning_effort"),
                agent_profile=run.get("agent_profile"),
                images=[image_ref(row) for row in self.repo.message_attachments(run_id, None)],
            )
            event, data = "run_started", {"trigger": trigger}
        elif snapshot.interrupts:
            escalation = snapshot.interrupts[0].value
            decision = self.repo.get_decision(escalation["id"])
            if decision is None:
                self._mark_awaiting(run_id, escalation, snapshot.values, announce=False)
                self.repo.task_done(key, "awaiting_approval")
                return "awaiting_approval"
            graph_input = Command(
                resume={
                    "escalation_id": decision["escalation_id"],
                    "decision": decision["decision"],
                    "reviewer": decision["reviewer"],
                    "comment": decision["comment"],
                }
            )
            event, data = "decision_applied", {"escalation_id": escalation["id"], "decision": decision["decision"]}
        elif snapshot.next:
            graph_input = None  # unfinished work from a crashed or timed-out attempt
            event, data = "run_resumed", {
                "trigger": trigger,
                "attempt": attempts,
                "from_checkpoint": snapshot.config["configurable"].get("checkpoint_id"),
                "next": list(snapshot.next),
            }
        else:
            reply = self.repo.pending_reply(run_id)
            if reply is None or snapshot.values.get("followup_id") == str(reply["id"]):
                # Nothing to do, or the reply already ran to the end before a crash: sync the read model.
                if reply is not None:
                    self.repo.mark_reply_applied(reply["id"])
                self._mark_finished(run_id, snapshot.values)
                self.repo.task_done(key, snapshot.values.get("status", "completed"))
                return "synced"
            # The requester replied to the finished conversation: continue it. The reply id in the state makes
            # this idempotent; a crash after this point resumes through ``snapshot.next`` above.
            graph_input = follow_up_input(
                snapshot.values, followup_id=str(reply["id"]), message=reply["message"],
                images=[image_ref(row) for row in self.repo.message_attachments(run_id, reply["id"])],
            )
            event, data = "follow_up_started", {"reply_id": reply["id"], "trigger": trigger}

        self.repo.update_run(run_id, status="running", pending_escalation=None)
        self.repo.audit(run_id, WORKER_ACTOR, event, data)
        try:
            self.graph.invoke(graph_input, config, durability="sync")
        except TRANSIENT_ERRORS as exc:
            self.repo.audit(run_id, WORKER_ACTOR, "transient_error", {"error": str(exc)[:2000]})
            raise RetryableRunError(str(exc)) from exc
        except (PermanentProviderError, GraphRecursionError, ValueError) as exc:
            self.fail(run_id, f"{type(exc).__name__}: {exc}")
            self.repo.task_done(key, "failed")
            return "failed"

        if decision is not None:
            self.repo.mark_decision_applied(decision["escalation_id"])
        snapshot = self.graph.get_state(config)
        if snapshot.values.get("followup_id") and not snapshot.next:
            self.repo.mark_reply_applied(int(snapshot.values["followup_id"]))
        if snapshot.interrupts:
            self._mark_awaiting(run_id, snapshot.interrupts[0].value, snapshot.values, announce=True)
            outcome = "awaiting_approval"
        else:
            self._mark_finished(run_id, snapshot.values)
            outcome = snapshot.values["status"]
        self.repo.task_done(key, outcome)
        return outcome

    def _mark_awaiting(self, run_id: str, escalation: dict[str, Any], values: dict[str, Any], *, announce: bool) -> None:
        self.repo.update_run(
            run_id, status="awaiting_approval", pending_escalation=escalation, step_count=values.get("step_count", 0)
        )
        if announce:
            self.repo.audit(run_id, WORKER_ACTOR, "approval_requested", escalation)

    def _mark_finished(self, run_id: str, values: dict[str, Any]) -> None:
        status = values.get("status", "completed")
        if status not in ("completed", "rejected"):
            status = "completed"
        self.repo.update_run(
            run_id,
            status=status,
            pending_escalation=None,
            final_answer=values.get("final_answer"),
            step_count=values.get("step_count", 0),
        )
        self.repo.audit(run_id, WORKER_ACTOR, f"run_{status}", {"final_answer": values.get("final_answer")})

    def fail(self, run_id: str, error: str) -> None:
        self.repo.update_run(run_id, status="failed", error=error[:4000])
        self.repo.audit(run_id, WORKER_ACTOR, "run_failed", {"error": error[:4000]})


def provider_model(settings: Settings, provider: ProviderName) -> str:
    return settings.openai_model if provider == "openai" else settings.anthropic_model
