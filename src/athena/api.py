"""HTTP API used by the Streamlit console (and by the tests and scripts, through the same endpoints).

Auth: ``Authorization: Bearer <token>``. Three kinds of token, all stored as SHA-256 hashes:

* CLI tokens from ``python -m athena.cli create-token``. ``reviewer`` tokens are admins; ``requester`` tokens are
  ordinary users without a daily limit.
* Guest sessions from ``POST /auth/guest`` (no sign-in): a new identity per console session.
* Google sessions from ``POST /auth/google``, which verifies a Google ID token. Verified emails listed in
  ``ATHENA_ADMIN_EMAILS`` are admins.

Everyone sees and decides only their own runs and connections; admins see and decide all runs and manage shared
connections. Runs on shared models (the server's providers, shared connections) count against a daily limit for
guests and Google users; runs on a user's own key do not. A run or connection the caller may not see is a 404.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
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

from athena.auth import identity as access
from athena.auth.google import (
    MAX_TOKEN_CHARS,
    GoogleUnavailable,
    GoogleVerifier,
    InvalidIdToken,
)
from athena.auth.identity import Identity
from athena.config import ProviderName, Settings, get_settings
from athena.connections import catalog, probe, secrets
from athena.connections.store import ConnectionStore, DuplicateName
from athena.db import create_pool
from athena.logging_setup import configure_logging
from athena.preferences import UserPreferences
from athena.providers import refs
from athena.queue import enqueue_advance, make_celery
from athena.repository import (
    RUN_STATUSES,
    DecisionConflict,
    QuotaExceeded,
    ReplyConflict,
    Repository,
)
from athena.runner import provider_model
from athena.tracing import get_tracer, init_tracing, run_context

log = logging.getLogger(__name__)

# Approving these escalations grants more LLM calls (a new step budget, or another try after invalid turns).
EXTENDING_ESCALATIONS = frozenset({"step_limit", "invalid_tool_calls"})


@dataclass
class AppState:
    settings: Settings
    repo: Repository
    celery: Any
    connections: ConnectionStore
    google: GoogleVerifier | None = None


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings)
    init_tracing(settings, "api")
    pool = create_pool(settings, min_size=1, max_size=10, name="athena-api")
    google = GoogleVerifier(settings.google_client_id, settings.google_jwks_url) if settings.google_client_id else None
    app.state.athena = AppState(settings=settings, repo=Repository(pool), celery=make_celery(settings),
                                connections=ConnectionStore(pool, settings), google=google)
    try:
        yield
    finally:
        pool.close()


app = FastAPI(title="ATHENA API", version="0.1.0", lifespan=lifespan)


def state(request: Request) -> AppState:
    return request.app.state.athena


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing bearer token", {"WWW-Authenticate": "Bearer"})
    return authorization[7:].strip()


def current_user(request: Request, authorization: Annotated[str | None, Header()] = None) -> Identity:
    """A CLI token first, then a console session; anything else is a 401."""
    token = _bearer(authorization)
    st = state(request)
    row = st.repo.resolve_token(token)
    if row is not None:
        return access.from_token_row(row)
    session = st.repo.resolve_session(token)
    if session is not None:
        return access.from_session_row(session, st.settings.admin_email_set())
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid, expired or revoked token",
                        {"WWW-Authenticate": "Bearer"})


User = Annotated[Identity, Depends(current_user)]


def _not_found(what: str) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, f"{what} not found")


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
    # Admins only: share the connection with everyone as a model under the daily limits.
    shared: bool = False


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    escalation_id: str = Field(min_length=1, max_length=100)
    decision: Literal["approve", "reject"]
    comment: str = Field(default="", max_length=2000)


class ReplyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=4000)


class GoogleSignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id_token: SecretStr = Field(min_length=1, max_length=MAX_TOKEN_CHARS)


def _summary(run: dict[str, Any]) -> dict[str, Any]:
    escalation = run.get("pending_escalation")
    return {
        "id": str(run["id"]),
        "task": run["task"],
        "provider": run["provider"],
        "model": run["model"],
        "status": run["status"],
        "created_by": run["created_by"],
        "shared_model": bool(run.get("shared_model")),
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


# Sessions -------------------------------------------------------------------------------------------------
def _session_view(token: str, expires_at: datetime) -> dict[str, Any]:
    # The session token is returned once, to the caller that asked for it; only its hash is stored.
    return {"token": token, "expires_at": expires_at.isoformat()}


@app.post("/auth/guest", status_code=status.HTTP_201_CREATED)
def start_guest_session(request: Request) -> dict[str, Any]:
    """A guest session for a visitor who has not signed in."""
    st = state(request)
    username = access.new_guest_username()
    token, expires_at = st.repo.create_session(
        kind="guest", username=username, email=None, email_verified=False, display_name="",
        ttl_hours=st.settings.session_ttl_hours,
    )
    st.repo.audit(None, f"user:{username}", "guest_session_started", {})
    return _session_view(token, expires_at)


@app.post("/auth/google", status_code=status.HTTP_201_CREATED)
def start_google_session(body: GoogleSignIn, request: Request) -> dict[str, Any]:
    """Exchange a Google ID token (from the console's Google sign-in) for an ATHENA session."""
    st = state(request)
    if st.google is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Google sign-in is not configured on this server")
    try:
        google = st.google.verify(body.id_token.get_secret_value())
    except InvalidIdToken as exc:
        detail = ("the Google sign-in has expired; sign in again" if exc.reason == "expired"
                  else "the Google ID token is not valid")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail) from exc
    except GoogleUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "Google sign-in is unavailable right now; try again shortly") from exc
    username = f"{access.GOOGLE_PREFIX}{google.sub}"
    token, expires_at = st.repo.create_session(
        kind="google", username=username, email=google.email, email_verified=google.email_verified,
        display_name=google.name[:200], ttl_hours=st.settings.session_ttl_hours,
    )
    admin = access.is_admin_email(google.email, google.email_verified, st.settings.admin_email_set())
    st.repo.audit(None, f"user:{username}", "google_session_started", {"admin": admin})
    return _session_view(token, expires_at)


@app.delete("/auth/session", status_code=status.HTTP_204_NO_CONTENT)
def end_session(
    request: Request, user: User, authorization: Annotated[str | None, Header()] = None
) -> Response:
    """Sign out: revokes the caller's console session. CLI tokens are left alone (revoke them with the CLI)."""
    if user.kind != "token":
        state(request).repo.revoke_session(_bearer(authorization))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# The caller -----------------------------------------------------------------------------------------------
def _quota(st: AppState, user: Identity) -> dict[str, Any] | None:
    limit = access.daily_limit(user, st.settings)
    if limit is None:
        return None
    used = st.repo.count_shared_runs_today(user.username)
    return {"limit": limit, "used": used, "remaining": max(0, limit - used),
            "resets_at": access.quota_resets_at(datetime.now(UTC)).isoformat()}


@app.get("/me")
def me(request: Request, user: User) -> dict[str, Any]:
    st = state(request)
    stored = st.repo.get_preferences(user.username) or {}
    try:
        preferences = UserPreferences.model_validate(stored)
    except ValidationError:  # saved by an older version with different options
        preferences = UserPreferences()
    return {
        "username": user.username,
        "display_name": user.display_name,
        "kind": user.kind,
        "role": user.role,
        "is_admin": user.is_admin,
        "can_review": user.is_admin,  # kept for older clients
        "preferences": preferences.model_dump(),
        "quota": _quota(st, user),
    }


@app.put("/me/preferences")
def save_preferences(body: UserPreferences, request: Request, user: User) -> dict[str, Any]:
    preferences = body.model_dump()
    state(request).repo.save_preferences(user.username, preferences)
    return preferences


@app.get("/config")
def server_config(request: Request, user: User) -> dict[str, Any]:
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
            "shared": True,
        })
    return options


def _connection_models(st: AppState, user: Identity) -> list[dict[str, Any]]:
    options = []
    for connection in st.connections.list_runnable(user.username):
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
                "shared": connection["shared"],
            })
    return options


def _resolve_model(st: AppState, body: RunCreate, user: Identity) -> tuple[str, str, str | None, bool]:
    """(provider, model, connection_id, shared_model) for a new run."""
    ref = body.model_ref or body.provider or st.settings.default_provider
    try:
        parsed = refs.parse(ref)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "unknown model; pick one from GET /models") from exc
    if isinstance(parsed, str):
        return parsed, provider_model(st.settings, parsed), None, True  # type: ignore[arg-type]
    connection = st.connections.get_usable(parsed.connection_id, user.username)
    if connection is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "that provider connection does not exist")
    if not connection["runnable"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"{connection['label']} connections cannot run ATHENA tasks")
    if connection["status"] != "connected" or parsed.model not in connection["models"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"{connection['name']} does not offer that model; verify the connection again")
    return connection["preset"], parsed.model, connection["id"], connection["shared"]


@app.get("/models")
def list_models(request: Request, user: User) -> dict[str, Any]:
    """Every model the caller can run on: the server's providers, then each verified usable connection's models."""
    st = state(request)
    return {"llm_mode": st.settings.llm_mode, "models": _server_models(st) + _connection_models(st, user)}


@app.get("/providers")
def list_providers(user: User) -> list[dict[str, Any]]:
    return [
        {"key": p.key, "label": p.label, "family": p.family, "base_url": p.base_url, "description": p.description,
         "icon": p.icon, "key_required": p.key_required, "base_url_editable": p.base_url_editable,
         "key_placeholder": p.key_placeholder, "key_url": p.key_url, "runnable": p.runnable, "note": p.note,
         "admin_only": p.admin_only}
        for p in catalog.PRESETS
    ]


@app.get("/connections")
def list_connections(request: Request, user: User) -> list[dict[str, Any]]:
    """The caller's own connections; admins also get the shared ones."""
    return state(request).connections.list_visible(user.username, user.is_admin)


def _preset_for(body: ConnectionIn, user: Identity) -> catalog.ProviderPreset:
    """The preset, after the checks that must happen before the server calls any URL."""
    try:
        preset = catalog.preset(body.preset)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    if preset.admin_only and not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only admins can connect providers at a custom URL")
    if body.shared and not user.is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only admins can share a connection")
    return preset


def _probe(st: AppState, body: ConnectionIn, user: Identity) -> tuple[catalog.ProviderPreset, str, probe.ProbeResult]:
    preset = _preset_for(body, user)
    base_url = (body.base_url if preset.base_url_editable and body.base_url else preset.base_url).strip()
    result = probe.probe(preset, base_url, body.api_key.get_secret_value().strip(),
                         timeout_s=st.settings.connection_timeout_s)
    return preset, base_url.rstrip("/"), result


def _probe_view(result: probe.ProbeResult) -> dict[str, Any]:
    return {"ok": result.ok, "message": result.message, "models": result.models, "status_code": result.status_code}


@app.post("/connections/test")
def test_connection(body: ConnectionIn, request: Request, user: User) -> dict[str, Any]:
    """Check a key and URL without saving anything. Backs the console's Verify button."""
    _, _, result = _probe(state(request), body, user)
    return _probe_view(result)


@app.post("/connections", status_code=status.HTTP_201_CREATED)
def create_connection(body: ConnectionIn, request: Request, user: User) -> dict[str, Any]:
    st = state(request)
    preset, base_url, result = _probe(st, body, user)
    if not result.ok:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"not saved: {result.message}")
    try:
        connection = st.connections.create(
            preset=preset.key, name=(body.name.strip() or preset.label)[:60], base_url=base_url,
            api_key=body.api_key.get_secret_value().strip(), created_by=user.username, result=result,
            owner=None if body.shared else user.username,
        )
    except secrets.SecretsUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    except DuplicateName as exc:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "a connection with this name already exists; choose another name") from exc
    st.repo.audit(None, f"user:{user.username}", "connection_added",
                  {"connection_id": connection["id"], "preset": preset.key, "models": len(result.models),
                   "shared": body.shared})
    return connection


@app.post("/connections/{connection_id}/verify")
def verify_connection(connection_id: uuid.UUID, request: Request, user: User) -> dict[str, Any]:
    st = state(request)
    if st.connections.get_manageable(str(connection_id), user.username, user.is_admin) is None:
        raise _not_found("connection")
    try:
        found = st.connections.credentials(str(connection_id))
    except secrets.SecretsUnavailable as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc)) from exc
    if found is None:
        raise _not_found("connection")
    connection, api_key = found
    result = probe.probe(catalog.preset(connection["preset"]), connection["base_url"], api_key,
                         timeout_s=st.settings.connection_timeout_s)
    updated = st.connections.record_verification(str(connection_id), result)
    st.repo.audit(None, f"user:{user.username}", "connection_verified",
                  {"connection_id": str(connection_id), "ok": result.ok})
    return {"connection": updated, "result": _probe_view(result)}


@app.delete("/connections/{connection_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_connection(connection_id: uuid.UUID, request: Request, user: User) -> Response:
    st = state(request)
    if st.connections.get_manageable(str(connection_id), user.username, user.is_admin) is None:
        raise _not_found("connection")
    outcome = st.connections.delete(str(connection_id))
    if outcome == "missing":
        raise _not_found("connection")
    if outcome == "in_use":
        raise HTTPException(status.HTTP_409_CONFLICT, "runs that are still active use this connection")
    st.repo.audit(None, f"user:{user.username}", "connection_removed", {"connection_id": str(connection_id)})
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# Runs -----------------------------------------------------------------------------------------------------
def _quota_error(st: AppState, user: Identity, exc: QuotaExceeded) -> HTTPException:
    now = datetime.now(UTC)
    retry_after = max(1, int((access.quota_resets_at(now) - now).total_seconds()))
    google_runs = st.settings.user_daily_runs if st.google is not None else None
    return HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, access.limit_message(user, exc.limit, google_runs),
                         {"Retry-After": str(retry_after)})


@app.post("/runs", status_code=status.HTTP_201_CREATED)
def create_run(
    body: RunCreate,
    request: Request,
    response: Response,
    user: User,
    idempotency_key: Annotated[str | None, Header(max_length=200)] = None,
) -> dict[str, Any]:
    st = state(request)
    if len(body.task) > st.settings.max_task_chars:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"task exceeds {st.settings.max_task_chars} chars")
    if body.max_steps is not None and body.max_steps > st.settings.max_steps:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"max_steps cannot exceed the server limit of {st.settings.max_steps}"
        )
    provider, model, connection_id, shared_model = _resolve_model(st, body, user)
    try:
        run, created = st.repo.create_run(
            task=body.task,
            provider=provider,
            model=model,
            max_steps=body.max_steps or st.settings.max_steps,
            created_by=user.username,
            idempotency_key=f"{user.username}:{idempotency_key}" if idempotency_key else None,
            connection_id=connection_id,
            shared_model=shared_model,
            daily_limit=access.daily_limit(user, st.settings),
        )
    except QuotaExceeded as exc:
        raise _quota_error(st, user, exc) from exc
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
    user: User,
    status_filter: Annotated[list[str] | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    mine: bool = False,
) -> list[dict[str, Any]]:
    """The caller's runs. Admins get everyone's unless they pass ``mine=true``."""
    statuses = [s for s in status_filter or [] if s]
    unknown = sorted(set(statuses) - set(RUN_STATUSES))
    if unknown:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"unknown status: {unknown}")
    created_by = None if user.is_admin and not mine else user.username
    return [_summary(run) for run in state(request).repo.list_runs(statuses or None, limit, created_by)]


def _visible_run(repo: Repository, run_id: str, user: Identity) -> dict[str, Any]:
    run = repo.get_run(run_id)
    if run is None or not access.can_see_run(user, run):
        raise _not_found("run")
    return run


def _isoformat_values(row: dict[str, Any], skip: str | None = None) -> dict[str, Any]:
    return {k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items() if k != skip}


@app.get("/runs/{run_id}")
def get_run(run_id: uuid.UUID, request: Request, user: User) -> dict[str, Any]:
    repo = state(request).repo
    run = _visible_run(repo, str(run_id), user)
    detail = _summary(run)
    detail["pending_escalation"] = run["pending_escalation"]
    detail["decisions"] = [_isoformat_values(d, skip="run_id") for d in repo.list_decisions(str(run_id))]
    detail["tool_executions"] = [_isoformat_values(row) for row in repo.list_tool_executions(str(run_id))]
    detail["events"] = [
        {"id": e["id"], "ts": e["ts"].isoformat(), "actor": e["actor"], "event": e["event"], "data": e["data"]}
        for e in repo.list_audit(str(run_id))
    ]
    return detail


@app.post("/runs/{run_id}/decision", status_code=status.HTTP_202_ACCEPTED)
def decide(run_id: uuid.UUID, body: DecisionIn, request: Request, user: User) -> dict[str, Any]:
    """Approve or reject a paused run. Its creator and admins may decide it."""
    st = state(request)
    run = _visible_run(st.repo, str(run_id), user)
    pending_kind = (run.get("pending_escalation") or {}).get("kind")
    if (body.decision == "approve" and pending_kind in EXTENDING_ESCALATIONS and run.get("shared_model")
            and not user.is_admin and access.daily_limit(user, st.settings) is not None):
        # The daily limit counts runs; approving these would buy more LLM calls on a shared model for free.
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "only an admin can let a run on a shared model continue past its step budget; "
                            "reject it and start a new run, or use your own API key")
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
            raise _not_found("run") from exc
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


@app.post("/runs/{run_id}/messages", status_code=status.HTTP_202_ACCEPTED)
def reply(run_id: uuid.UUID, body: ReplyIn, request: Request, user: User) -> dict[str, Any]:
    """Reply to a finished run: the agents continue the same conversation with the run's model.

    Only the run's creator may reply. On a shared model a reply counts against the daily limit like a new run.
    409 while the run is still working or waiting for a review.
    """
    st = state(request)
    run = _visible_run(st.repo, str(run_id), user)
    if run["created_by"] != user.username:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only the person who started this run can reply to it")
    message = body.message.strip()
    if not message or len(message) > st.settings.max_task_chars:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"a reply needs 1 to {st.settings.max_task_chars} characters")
    try:
        added = st.repo.add_reply(run_id=str(run_id), created_by=user.username, message=message,
                                  daily_limit=access.daily_limit(user, st.settings))
    except KeyError as exc:
        raise _not_found("run") from exc
    except ReplyConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "the run is still working or waiting for a review; reply when it has finished") from exc
    except QuotaExceeded as exc:
        raise _quota_error(st, user, exc) from exc
    try:
        enqueue_advance(st.celery, str(run_id), f"reply:{added['id']}")
    except Exception as exc:  # noqa: BLE001 - the reply is recorded and the run queued; worker recovery picks it up
        log.exception("could not enqueue the reply to run %s", run_id)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE,
                            "reply recorded but could not be queued; it will run when a worker restarts") from exc
    return {"run_id": str(run_id), "reply_id": added["id"], "status": "queued"}