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
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from athena.config import ProviderName, Settings, get_settings
from athena.connections import catalog, probe, secrets
from athena.connections.store import ConnectionStore, DuplicateName
from athena.db import create_pool
from athena.logging_setup import configure_logging
from athena.preferences import UserPreferences
from athena.providers import refs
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
    connections: ConnectionStore


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings)
    init_tracing(settings, "api")
    pool = create_pool(settings, min_size=1, max_size=10, name="athena-api")
    app.state.athena = AppState(settings=settings, repo=Repository(pool), celery=make_celery(settings),
                                connections=ConnectionStore(pool, settings))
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
    # A value from GET /models: "openai", "anthropic", or "connection:<id>/<model>". Takes precedence over provider.
    model_ref: str | None = Field(default=None, max_length=400)
    # LLM calls allowed before the run asks a reviewer for more; at most the server's ATHENA_MAX_STEPS.
    max_steps: int | None = Field(default=None, ge=2, le=100)


class ConnectionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preset: str = Field(min_length=1, max_length=40)
    name: str = Field(default="", max_length=60)
    base_url: str = Field(default="", max_length=500)
    api_key: SecretStr = Field(default=SecretStr(""))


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


# Models and provider connections -------------------------------------------------------------------------
def _server_models(st: AppState) -> list[dict[str, Any]]:
    """The providers configured by environment variables. Replay mode serves them from recordings."""
    options = []
    for name in refs.SERVER_PROVIDERS:
        secret = st.settings.openai_api_key if name == "openai" else st.settings.anthropic_api_key
        available = st.settings.llm_mode == "replay" or (secret is not None and bool(secret.get_secret_value()))
        options.append({
            "ref": name,
            "provider": name,
            "provider_label": "OpenAI" if name == "openai" else "Anthropic",
            "model": provider_model(st.settings, name),  # type: ignore[arg-type]
            "source": "server",
            "connection_id": None,
            "available": available,
            "default": name == st.settings.default_provider,
        })
    return options


def _connection_models(st: AppState) -> list[dict[str, Any]]:
    options = []
    for connection in st.connections.list():
        if connection["status"] != "connected" or not connection["runnable"]:
            continue
        for model in connection["models"]:
            options.append({
                "ref": refs.connection_ref(connection["id"], model),
                "provider": connection["preset"],
                "provider_label": connection["name"],
                "model": model,
                "source": "connection",
                "connection_id": connection["id"],
                "available": True,
                "default": False,
            })
    return options


def _resolve_model(st: AppState, body: RunCreate) -> tuple[str, str, str | None]:
    """(provider, model, connection_id) for a new run."""
    ref = body.model_ref or body.provider or st.settings.default_provider
    try:
        parsed = refs.parse(ref)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "unknown model; pick one from GET /models") from exc
    if isinstance(parsed, str):
        return parsed, provider_model(st.settings, parsed), None  # type: ignore[arg-type]
    connection = st.connections.get(parsed.connection_id)
    if connection is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "that provider connection does not exist")
    if not connection["runnable"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"{connection['label']} connections cannot run ATHENA tasks")
    if connection["status"] != "connected" or parsed.model not in connection["models"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"{connection['name']} does not offer that model; verify the connection again")
    return connection["preset"], parsed.model, connection["id"]


@app.get("/models")
def list_models(request: Request, user: Annotated[User, Depends(current_user)]) -> dict[str, Any]:
    """Every model a new run can use: the server's providers, then each verified connection's models."""
    st = state(request)
    return {"llm_mode": st.settings.llm_mode, "models": _server_models(st) + _connection_models(st)}


@app.get("/providers")
def list_providers(user: Annotated[User, Depends(current_user)]) -> list[dict[str, Any]]:
    return [
        {"key": p.key, "label": p.label, "family": p.family, "base_url": p.base_url, "description": p.description,
         "icon": p.icon, "key_required": p.key_required, "base_url_editable": p.base_url_editable,
         "key_placeholder": p.key_placeholder, "key_url": p.key_url, "runnable": p.runnable, "note": p.note}
        for p in catalog.PRESETS
    ]


@app.get("/connections")
def list_connections(request: Request, user: Annotated[User, Depends(current_user)]) -> list[dict[str, Any]]:
    return state(request).connections.list()


def _probe(st: AppState, body: ConnectionIn) -> tuple[catalog.ProviderPreset, str, probe.ProbeResult]:
    try:
        preset = catalog.preset(body.preset)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    base_url = (body.base_url if preset.base_url_editable and body.base_url else preset.base_url).strip()
    result = probe.probe(preset, base_url, body.api_key.get_secret_value().strip(),
                         timeout_s=st.settings.connection_timeout_s)
    return preset, base_url.rstrip("/"), result


def _probe_view(result: probe.ProbeResult) -> dict[str, Any]:
    return {"ok": result.ok, "message": result.message, "models": result.models, "status_code": result.status_code}


@app.post("/connections/test")
def test_connection(body: ConnectionIn, request: Request, user: Annotated[User, Depends(reviewer)]) -> dict[str, Any]:
    """Check a key and URL without saving anything. Backs the console's Verify button."""
    _, _, result = _probe(state(request), body)
    return _probe_view(result)


@app.post("/connections", status_code=status.HTTP_201_CREATED)
def create_connection(
    body: ConnectionIn, request: Request, user: Annotated[User, Depends(reviewer)]
) -> dict[str, Any]:
    st = state(request)
    preset, base_url, result = _probe(st, body)
    if not result.ok:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"not saved: {result.message}")
    try:
        connection = st.connections.create(
            preset=preset.key, name=(body.name.strip() or preset.label)[:60], base_url=base_url,
            api_key=body.api_key.get_secret_value().strip(), created_by=user.username, result=result,
        )
    except secrets.SecretsUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except DuplicateName as exc:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "a connection with this name already exists; choose another name") from exc
    st.repo.audit(None, f"user:{user.username}", "connection_added",
                  {"connection_id": connection["id"], "preset": preset.key, "models": len(result.models)})
    return connection


@app.post("/connections/{connection_id}/verify")
def verify_connection(
    connection_id: uuid.UUID, request: Request, user: Annotated[User, Depends(reviewer)]
) -> dict[str, Any]:
    st = state(request)
    try:
        found = st.connections.credentials(str(connection_id))
    except secrets.SecretsUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "connection not found")
    connection, api_key = found
    result = probe.probe(catalog.preset(connection["preset"]), connection["base_url"], api_key,
                         timeout_s=st.settings.connection_timeout_s)
    updated = st.connections.record_verification(str(connection_id), result)
    st.repo.audit(None, f"user:{user.username}", "connection_verified",
                  {"connection_id": str(connection_id), "ok": result.ok})
    return {"connection": updated, "result": _probe_view(result)}


@app.delete("/connections/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_connection(connection_id: uuid.UUID, request: Request, user: Annotated[User, Depends(reviewer)]) -> Response:
    st = state(request)
    outcome = st.connections.delete(str(connection_id))
    if outcome == "missing":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "connection not found")
    if outcome == "in_use":
        raise HTTPException(status.HTTP_409_CONFLICT, "runs that are still active use this connection")
    st.repo.audit(None, f"user:{user.username}", "connection_removed", {"connection_id": str(connection_id)})
    return Response(status_code=status.HTTP_204_NO_CONTENT)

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
    provider, model, connection_id = _resolve_model(st, body)
    run, created = st.repo.create_run(
        task=body.task,
        provider=provider,
        model=model,
        max_steps=body.max_steps or st.settings.max_steps,
        created_by=user.username,
        idempotency_key=f"{user.username}:{idempotency_key}" if idempotency_key else None,
        connection_id=connection_id,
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
