"""HTTP API used by the Streamlit UI (and by the tests, through the same endpoints).

Auth: ``Authorization: Bearer <token>``. Tokens are issued with ``python -m athena.cli create-token`` and stored
as SHA-256 hashes. Role ``requester`` may start and view runs; role ``reviewer`` may also decide escalations.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from athena.config import ProviderName, Settings, get_settings
from athena.db import create_pool
from athena.logging_setup import configure_logging
from athena.preferences import UserPreferences
from athena.queue import enqueue_advance, make_celery
from athena.repository import RUN_STATUSES, DecisionConflict, Repository
from athena.runner import provider_model
from athena.tracing import get_tracer, init_tracing, run_context

log = logging.getLogger(__name__)


@dataclass
class AppState:
    settings: Settings
    repo: Repository
    celery: Any


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings)
    init_tracing(settings, "api")
    pool = create_pool(settings, min_size=1, max_size=10, name="athena-api")
    app.state.athena = AppState(settings=settings, repo=Repository(pool), celery=make_celery(settings))
    try:
        yield
    finally:
        pool.close()


app = FastAPI(title="ATHENA API", version="0.1.0", lifespan=lifespan)


def state(request: Request) -> AppState:
    return request.app.state.athena


@dataclass(frozen=True)
class User:
    username: str
    role: Literal["requester", "reviewer"]


def current_user(
    request: Request, authorization: Annotated[str | None, Header()] = None
) -> User:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token", {"WWW-Authenticate": "Bearer"})
    row = state(request).repo.resolve_token(authorization[7:].strip())
    if row is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid or revoked token", {"WWW-Authenticate": "Bearer"})
    return User(username=row["username"], role=row["role"])


def reviewer(user: Annotated[User, Depends(current_user)]) -> User:
    if user.role != "reviewer":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "the reviewer role is required to decide escalations")
    return user


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: str = Field(min_length=1, max_length=4000)
    provider: ProviderName | None = None
    # LLM calls allowed before the run asks a reviewer for more; at most the server's ATHENA_MAX_STEPS.
    max_steps: int | None = Field(default=None, ge=2, le=100)


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    escalation_id: str = Field(min_length=1, max_length=100)
    decision: Literal["approve", "reject"]
    comment: str = Field(default="", max_length=2000)


def _summary(run: dict[str, Any]) -> dict[str, Any]:
    escalation = run.get("pending_escalation")
    return {
        "id": str(run["id"]),
        "task": run["task"],
        "provider": run["provider"],
        "model": run["model"],
        "status": run["status"],
        "created_by": run["created_by"],
        "step_count": run["step_count"],
        "max_steps": run["max_steps"],
        "final_answer": run["final_answer"],
        "error": run["error"],
        "created_at": run["created_at"].isoformat(),
        "updated_at": run["updated_at"].isoformat(),
        "pending_escalation": (
            {"id": escalation["id"], "kind": escalation["kind"], "agent": escalation["agent"],
             "reason": escalation["reason"], "created_at": escalation.get("created_at"),
             "actions": [call["name"] for call in escalation.get("tool_calls", [])]}
            if escalation else None
        ),
    }


@app.get("/healthz")
def healthz(request: Request) -> dict[str, Any]:
    st = state(request)
    with st.repo.pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok", "llm_mode": st.settings.llm_mode}


@app.get("/me")
def me(request: Request, user: Annotated[User, Depends(current_user)]) -> dict[str, Any]:
    stored = state(request).repo.get_preferences(user.username) or {}
    try:
        preferences = UserPreferences.model_validate(stored)
    except ValidationError:  # saved by an older version with different options
        preferences = UserPreferences()
    return {
        "username": user.username,
        "role": user.role,
        "can_review": user.role == "reviewer",
        "preferences": preferences.model_dump(),
    }


@app.put("/me/preferences")
def save_preferences(
    body: UserPreferences, request: Request, user: Annotated[User, Depends(current_user)]
) -> dict[str, Any]:
    preferences = body.model_dump()
    state(request).repo.save_preferences(user.username, preferences)
    return preferences


@app.get("/config")
def server_config(request: Request, user: Annotated[User, Depends(current_user)]) -> dict[str, Any]:
    """Non-secret server configuration. Reports whether a provider key is set, never the key."""
    settings = state(request).settings

    def key_set(secret: Any) -> bool:
        return secret is not None and bool(secret.get_secret_value())

    return {
        "version": app.version,
        "llm_mode": settings.llm_mode,
        "default_provider": settings.default_provider,
        "providers": {
            "openai": {"model": settings.openai_model, "key_configured": key_set(settings.openai_api_key)},
            "anthropic": {"model": settings.anthropic_model, "key_configured": key_set(settings.anthropic_api_key)},
        },
        "max_steps": settings.max_steps,
        "max_task_chars": settings.max_task_chars,
    }


@app.post("/runs", status_code=status.HTTP_201_CREATED)
def create_run(
    body: RunCreate,
    request: Request,
    response: Response,
    user: Annotated[User, Depends(current_user)],
    idempotency_key: Annotated[str | None, Header(max_length=200)] = None,
) -> dict[str, Any]:
    st = state(request)
    if len(body.task) > st.settings.max_task_chars:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"task exceeds {st.settings.max_task_chars} chars")
    if body.max_steps is not None and body.max_steps > st.settings.max_steps:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"max_steps cannot exceed the server limit of {st.settings.max_steps}"
        )
    provider: ProviderName = body.provider or st.settings.default_provider
    run, created = st.repo.create_run(
        task=body.task,
        provider=provider,
        model=provider_model(st.settings, provider),
        max_steps=body.max_steps or st.settings.max_steps,
        created_by=user.username,
        idempotency_key=f"{user.username}:{idempotency_key}" if idempotency_key else None,
    )
    run_id = str(run["id"])
    if not created:
        response.status_code = status.HTTP_200_OK
        return _summary(run)
    st.repo.audit(run_id, f"user:{user.username}", "run_created", {"provider": provider})
    try:
        enqueue_advance(st.celery, run_id, "start")
    except Exception as exc:  # noqa: BLE001 - the run row exists; worker start-up recovery will queue it
        log.exception("could not enqueue run %s", run_id)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"run {run_id} was recorded but could not be queued; it will start when a worker restarts",
        ) from exc
    return _summary(run)


@app.get("/runs")
def list_runs(
    request: Request,
    user: Annotated[User, Depends(current_user)],
    status_filter: Annotated[list[str] | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[dict[str, Any]]:
    statuses = [s for s in status_filter or [] if s]
    unknown = sorted(set(statuses) - set(RUN_STATUSES))
    if unknown:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"unknown status: {unknown}")
    return [_summary(run) for run in state(request).repo.list_runs(statuses or None, limit)]


@app.get("/runs/{run_id}")
def get_run(run_id: uuid.UUID, request: Request, user: Annotated[User, Depends(current_user)]) -> dict[str, Any]:
    repo = state(request).repo
    run = repo.get_run(str(run_id))
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found")
    detail = _summary(run)
    detail["pending_escalation"] = run["pending_escalation"]
    detail["decisions"] = [
        {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in d.items() if k != "run_id"}
        for d in repo.list_decisions(str(run_id))
    ]
    detail["tool_executions"] = [
        {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items()}
        for row in repo.list_tool_executions(str(run_id))
    ]
    detail["events"] = [
        {"id": e["id"], "ts": e["ts"].isoformat(), "actor": e["actor"], "event": e["event"], "data": e["data"]}
        for e in repo.list_audit(str(run_id))
    ]
    return detail


@app.post("/runs/{run_id}/decision", status_code=status.HTTP_202_ACCEPTED)
def decide(
    run_id: uuid.UUID, body: DecisionIn, request: Request, user: Annotated[User, Depends(reviewer)]
) -> dict[str, Any]:
    st = state(request)
    with run_context(str(run_id)), get_tracer().start_as_current_span("athena.api.decision") as span:
        span.set_attribute("athena.escalation_id", body.escalation_id)
        span.set_attribute("athena.decision", body.decision)
        try:
            decision = st.repo.record_decision(
                run_id=str(run_id),
                escalation_id=body.escalation_id,
                decision=body.decision,
                reviewer=user.username,
                comment=body.comment,
            )
        except KeyError as exc:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "run not found") from exc
        except DecisionConflict as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
        try:
            enqueue_advance(st.celery, str(run_id), f"decision:{body.escalation_id}")
        except Exception as exc:  # noqa: BLE001
            log.exception("could not enqueue decision for run %s", run_id)
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "decision recorded but could not be queued; it will apply when a worker restarts",
            ) from exc
    return {
        "run_id": str(run_id),
        "escalation_id": decision["escalation_id"],
        "decision": decision["decision"],
        "reviewer": decision["reviewer"],
        "status": "queued",
    }
