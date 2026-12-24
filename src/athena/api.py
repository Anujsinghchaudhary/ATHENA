"""HTTP API used by the Streamlit console (and by the tests and scripts, through the same endpoints).

Auth: ``Authorization: Bearer <token>``. Three kinds of token, all stored as SHA-256 hashes:

* CLI tokens from ``python -m athena.cli create-token``. ``reviewer`` tokens are admins; ``requester`` tokens are
  ordinary users without a daily limit.
* Guest sessions from ``POST /auth/guest`` (no sign-in): a new identity per console session.
* Google sessions from ``POST /auth/google``, which verifies a Google ID token. Verified emails listed in
  ``ATHENA_ADMIN_EMAILS`` are admins.

Everyone sees and decides only their own runs and connections, and sees only their own skills and custom agents;
admins see and decide all runs and manage shared
connections. Runs on shared models (the server's providers, shared connections) count against a daily limit for
guests and Google users; runs on a user's own key do not. A run or connection the caller may not see is a 404.
"""

from __future__ import annotations

import contextlib
import json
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
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from athena import images, skills
from athena.agents import (
    AGENT_NAME,
    MAX_SKILLS_PER_RUN,
    build_profile,
    compose_instructions,
)
from athena.auth import identity as access
from athena.auth.google import (
    MAX_TOKEN_CHARS,
    GoogleUnavailable,
    GoogleVerifier,
    InvalidIdToken,
)
from athena.auth.identity import Identity
from athena.config import IMAGE_MAX_BYTES_CEILING, ProviderName, Settings, get_settings
from athena.connections import catalog, probe, secrets
from athena.connections.store import ConnectionStore, DuplicateName
from athena.db import create_pool
from athena.library import DuplicateName as DuplicateAgentName
from athena.library import LibraryStore, LimitReached
from athena.logging_setup import configure_logging
from athena.preferences import UserPreferences
from athena.providers import capabilities, refs
from athena.queue import enqueue_advance, make_celery
from athena.repository import (
    RUN_STATUSES,
    DecisionConflict,
    NewAttachment,
    QuotaExceeded,
    ReplyConflict,
    Repository,
    attachment_view,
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
    library: LibraryStore
    google: GoogleVerifier | None = None


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_logging(settings)
    init_tracing(settings, "api")
    pool = create_pool(settings, min_size=1, max_size=10, name="athena-api")
    google = GoogleVerifier(settings.google_client_id, settings.google_jwks_url) if settings.google_client_id else None
    app.state.athena = AppState(settings=settings, repo=Repository(pool), celery=make_celery(settings),
                                connections=ConnectionStore(pool, settings), library=LibraryStore(pool),
                                google=google)
    try:
        yield
    finally:
        pool.close()


app = FastAPI(title="ATHENA API", version="0.1.0", lifespan=lifespan)

# Upper bounds for request validation; the ATHENA_IMAGE_* settings (checked per request) are at most these.
MAX_IMAGE_B64_CHARS = 4 * -(-IMAGE_MAX_BYTES_CEILING // 3)
MAX_IMAGES_PER_REQUEST = 16
_JSON_OVERHEAD_BYTES = 1024 * 1024


def max_body_bytes(settings: Settings) -> int:
    """The largest request body: a message with the most images at the largest size, base64 encoded."""
    per_image = 4 * -(-settings.image_max_bytes // 3)
    return settings.image_max_per_message * per_image + _JSON_OVERHEAD_BYTES


class _BodyTooLarge(Exception):
    pass


class BodySizeLimit:
    """413 for bodies over ``max_body_bytes``: by Content-Length before anything is read, or while counting a
    chunked body (buffered up to the limit, then passed on)."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner

    @staticmethod
    async def _reject(send: Any, limit: int) -> None:
        body = json.dumps({"detail": {"code": "request_too_large",
                                      "message": f"the request is larger than {limit:,} bytes"}}).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.inner(scope, receive, send)
            return
        limit = max_body_bytes(get_settings())
        headers = dict(scope.get("headers") or [])
        length = headers.get(b"content-length")
        if length is not None:
            try:
                too_large = int(length) > limit
            except ValueError:
                too_large = False
            if too_large:
                await self._reject(send, limit)
                return
            await self.inner(scope, receive, send)
            return
        if scope.get("method") in ("GET", "HEAD", "DELETE", "OPTIONS"):
            await self.inner(scope, receive, send)
            return
        messages, received = [], 0
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break
            received += len(message.get("body", b""))
            if received > limit:
                await self._reject(send, limit)
                return
            if not message.get("more_body"):
                break

        async def replay() -> Any:
            return messages.pop(0) if messages else await receive()

        await self.inner(scope, replay, send)


app.add_middleware(BodySizeLimit)


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's 422 without the ``input`` it normally echoes, which could be image data or a secret."""
    errors = [{"loc": list(error.get("loc", ())), "msg": error.get("msg", ""), "type": error.get("type", "")}
              for error in exc.errors()]
    return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, content={"detail": jsonable_encoder(errors)})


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


class ImageIn(BaseModel):
    """An attached image. The bytes decide the format (athena.images); ``media_type`` is only the client's claim."""

    model_config = ConfigDict(extra="forbid")

    media_type: str = Field(default="", max_length=100)
    data_b64: str = Field(min_length=1, max_length=MAX_IMAGE_B64_CHARS)
    filename: str = Field(default="", max_length=500)


class RunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task: str = Field(min_length=1, max_length=4000)
    # Images for the agents to look at; at most ATHENA_IMAGE_MAX_PER_MESSAGE, on a model with vision.
    images: list[ImageIn] = Field(default_factory=list, max_length=MAX_IMAGES_PER_REQUEST)
    provider: ProviderName | None = None
    # A value from GET /models: "openai", "anthropic", or "connection:<id>/<model>". Takes precedence over provider.
    # "auto" picks the most efficient free model (GET /models "auto").
    model_ref: str | None = Field(default=None, max_length=400)
    # One of the chosen model's GET /models "reasoning_efforts"; None uses the server setting.
    reasoning_effort: capabilities.ReasoningEffort | None = None
    # LLM calls allowed before the run asks a reviewer for more; at most the server's ATHENA_MAX_STEPS.
    max_steps: int | None = Field(default=None, ge=2, le=100)
    # The caller's custom agent and extra skills (GET /agents, GET /skills); the run keeps a snapshot of them.
    agent_id: uuid.UUID | None = None
    skill_ids: list[uuid.UUID] = Field(default_factory=list, max_length=MAX_SKILLS_PER_RUN)


class SkillUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # The SKILL.md text; the console reads uploaded .md and .zip files into it (athena.skills.skill_text_from_upload).
    content: str = Field(min_length=1, max_length=skills.MAX_SKILL_BYTES)


class SkillInstall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(min_length=1, max_length=500)


class AgentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=40)
    description: str = Field(default="", max_length=200)
    role: str = Field(default="", max_length=4000)
    rules: str = Field(default="", max_length=4000)
    style: str = Field(default="", max_length=1000)
    skill_ids: list[uuid.UUID] = Field(default_factory=list, max_length=MAX_SKILLS_PER_RUN)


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
    images: list[ImageIn] = Field(default_factory=list, max_length=MAX_IMAGES_PER_REQUEST)


class GoogleSignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id_token: SecretStr = Field(min_length=1, max_length=MAX_TOKEN_CHARS)


def _summary(run: dict[str, Any]) -> dict[str, Any]:
    escalation = run.get("pending_escalation")
    profile = run.get("agent_profile") or {}
    agent = profile.get("agent")
    return {
        "id": str(run["id"]),
        "task": run["task"],
        "provider": run["provider"],
        "model": run["model"],
        "status": run["status"],
        "created_by": run["created_by"],
        "shared_model": bool(run.get("shared_model")),
        "reasoning_effort": run.get("reasoning_effort"),
        # Names only: the instructions stay in the run's snapshot.
        "agent": {"id": agent["id"], "name": agent["name"]} if agent else None,
        "skills": [skill["name"] for skill in profile.get("skills") or []],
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
        "image_max_per_message": settings.image_max_per_message,
        "image_max_bytes": settings.image_max_bytes,
    }


# Models and provider connections -------------------------------------------------------------------------
_SERVER_FAMILIES = {"openai": "openai_responses", "anthropic": "anthropic"}


def _described(option: dict[str, Any], family: str, settings: Settings) -> dict[str, Any]:
    """The option plus what the picker shows: tier (free/paid), company (logo), reasoning efforts and vision."""
    efforts = capabilities.reasoning_efforts(family, option["provider"], option["model"],
                                             server=option["source"] == "server")
    return {
        **option,
        "tier": capabilities.tier(option),
        "company": capabilities.company(option["provider"], option["model"]),
        "reasoning_efforts": list(efforts),
        "default_effort": capabilities.default_effort(efforts, capabilities.configured_effort(family, settings)),
        "vision": capabilities.supports_vision(family, option["provider"], option["model"]),
    }


def _server_models(st: AppState) -> list[dict[str, Any]]:
    """The providers configured by environment variables. Replay mode serves them from recordings."""
    options = []
    for name in refs.SERVER_PROVIDERS:
        secret = st.settings.openai_api_key if name == "openai" else st.settings.anthropic_api_key
        available = st.settings.llm_mode == "replay" or (secret is not None and bool(secret.get_secret_value()))
        options.append(_described({
            "ref": name,
            "provider": name,
            "provider_label": "OpenAI" if name == "openai" else "Anthropic",
            "model": provider_model(st.settings, name),  # type: ignore[arg-type]
            "source": "server",
            "connection_id": None,
            "available": available,
            "default": name == st.settings.default_provider,
            "shared": True,
        }, _SERVER_FAMILIES[name], st.settings))
    return options


def _connection_models(st: AppState, user: Identity) -> list[dict[str, Any]]:
    options = []
    for connection in st.connections.list_runnable(user.username):
        if connection["status"] != "connected" or not connection["runnable"]:
            continue
        preset = catalog.BY_KEY.get(connection["preset"])
        family = preset.family if preset else "chat_completions"
        for model in connection["models"]:
            options.append(_described({
                "ref": refs.connection_ref(connection["id"], model),
                "provider": connection["preset"],
                "provider_label": connection["name"],
                "model": model,
                "source": "connection",
                "connection_id": connection["id"],
                "available": True,
                "default": False,
                "shared": connection["shared"],
            }, family, st.settings))
    return options


@dataclass(frozen=True)
class ResolvedModel:
    provider: str
    model: str
    connection_id: str | None
    shared_model: bool
    reasoning_effort: str | None
    vision: bool = False


def _auto_pick(st: AppState, user: Identity, options: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The Auto model for this caller: shared models only while the caller has daily free runs left."""
    quota = _quota(st, user)
    return capabilities.pick_auto(options, shared_quota_left=quota is None or quota["remaining"] > 0)


def _concrete_ref(st: AppState, body: RunCreate, user: Identity) -> str:
    ref = body.model_ref or body.provider or st.settings.default_provider
    if ref != refs.AUTO:
        return ref
    picked = _auto_pick(st, user, _server_models(st) + _connection_models(st, user))
    if picked is not None and body.images and not picked.get("vision"):
        # Images need a model that can see them: the most efficient free one with vision, if there is one.
        vision = [o for o in _server_models(st) + _connection_models(st, user) if o.get("vision")]
        picked = _auto_pick(st, user, vision) or picked
    if picked is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "no free model is available for Auto")
    return str(picked["ref"])


def _checked_effort(effort: str | None, efforts: tuple[str, ...], model: str, *, auto: bool = False) -> str | None:
    """The run's effort. With Auto the server may pick another model than the page showed, so an effort that
    model lacks is dropped (the run uses its setting) instead of refusing a model the caller never chose."""
    if effort is None:
        return None
    if effort not in efforts and auto:
        return None
    if not efforts:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"{model} does not support a reasoning effort; leave reasoning_effort out")
    if effort not in efforts:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"{model} accepts reasoning effort {', '.join(efforts)}, not {effort}")
    return effort


def _resolve_model(st: AppState, body: RunCreate, user: Identity) -> ResolvedModel:
    """The provider, model, connection and validated reasoning effort for a new run."""
    auto = (body.model_ref or body.provider) == refs.AUTO
    try:
        parsed = refs.parse(_concrete_ref(st, body, user))
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "unknown model; pick one from GET /models") from exc
    if isinstance(parsed, str):
        model = provider_model(st.settings, parsed)  # type: ignore[arg-type]
        efforts = capabilities.reasoning_efforts(_SERVER_FAMILIES[parsed], parsed, model, server=True)
        return ResolvedModel(parsed, model, None, True,
                             _checked_effort(body.reasoning_effort, efforts, model, auto=auto),
                             capabilities.supports_vision(_SERVER_FAMILIES[parsed], parsed, model))
    connection = st.connections.get_usable(parsed.connection_id, user.username)
    if connection is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "that provider connection does not exist")
    if not connection["runnable"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"{connection['label']} connections cannot run ATHENA tasks")
    if connection["status"] != "connected" or parsed.model not in connection["models"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            f"{connection['name']} does not offer that model; verify the connection again")
    preset = catalog.BY_KEY.get(connection["preset"])
    family = preset.family if preset else "chat_completions"
    efforts = capabilities.reasoning_efforts(family, connection["preset"], parsed.model)
    return ResolvedModel(connection["preset"], parsed.model, connection["id"], connection["shared"],
                         _checked_effort(body.reasoning_effort, efforts, parsed.model, auto=auto),
                         capabilities.supports_vision(family, connection["preset"], parsed.model))


@app.get("/models")
def list_models(request: Request, user: User) -> dict[str, Any]:
    """Every model the caller can run on: the server's providers, then each verified usable connection's models.
    ``auto.ref`` is the model ``model_ref="auto"`` runs on now (None when no free model is available)."""
    st = state(request)
    options = _server_models(st) + _connection_models(st, user)
    picked = _auto_pick(st, user, options)
    return {"llm_mode": st.settings.llm_mode, "models": options,
            "auto": {"ref": picked["ref"] if picked else None}}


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


# Skills and custom agents ----------------------------------------------------------------------------------
# Saved per user. A skill is only SKILL.md text that is added to the agents' prompts; nothing in it runs.
def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail)


def _save_skill(st: AppState, user: Identity, text: str, source: str, source_url: str | None,
                response: Response) -> dict[str, Any]:
    try:
        parsed = skills.parse_skill_md(text)
    except skills.InvalidSkill as exc:
        raise _unprocessable(str(exc)) from exc
    try:
        skill, created = st.library.save_skill(user.username, parsed, source, source_url)
    except LimitReached as exc:
        raise _unprocessable(f"you already have {skills.MAX_SKILLS_PER_USER} skills, the most ATHENA keeps; "
                             "remove one first") from exc
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    st.repo.audit(None, f"user:{user.username}", "skill_installed", {"skill_id": skill["id"], "source": source})
    # Skills are keyed by name, so say whether this replaced the caller's skill of the same name.
    return {**skill, "created": created}


@app.get("/skills")
def list_skills(request: Request, user: User) -> list[dict[str, Any]]:
    """The caller's skills, without their instructions."""
    return state(request).library.list_skills(user.username)


@app.get("/skills/{skill_id}")
def get_skill(skill_id: uuid.UUID, request: Request, user: User) -> dict[str, Any]:
    skill = state(request).library.get_skill(str(skill_id), user.username)
    if skill is None:
        raise _not_found("skill")
    return skill


@app.post("/skills", status_code=status.HTTP_201_CREATED)
def upload_skill(body: SkillUpload, request: Request, response: Response, user: User) -> dict[str, Any]:
    """Install a SKILL.md. A skill with the same name is updated (200) instead of added (201)."""
    return _save_skill(state(request), user, body.content, "upload", None, response)


@app.post("/skills/github", status_code=status.HTTP_201_CREATED)
def install_github_skill(body: SkillInstall, request: Request, response: Response, user: User) -> dict[str, Any]:
    """Install the SKILL.md at a GitHub address. Only raw.githubusercontent.com is ever requested."""
    st = state(request)
    try:
        text = skills.fetch_github_skill(body.url, timeout_s=st.settings.skill_fetch_timeout_s)
    except ValueError as exc:  # InvalidSkill: an address ATHENA does not accept, or no SKILL.md there
        raise _unprocessable(str(exc)) from exc
    except skills.SkillFetchError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    return _save_skill(st, user, text, "github", skills.github_address(body.url), response)


@app.delete("/skills/{skill_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_skill(skill_id: uuid.UUID, request: Request, user: User) -> Response:
    """Remove a skill; it is also taken out of the caller's agents. Runs keep their own snapshot."""
    st = state(request)
    if not st.library.delete_skill(str(skill_id), user.username):
        raise _not_found("skill")
    st.repo.audit(None, f"user:{user.username}", "skill_removed", {"skill_id": str(skill_id)})
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _owned_skills(st: AppState, user: Identity, skill_ids: list[str]) -> list[dict[str, Any]]:
    """The caller's skills for ``skill_ids`` (deduplicated, in order); 422 when any is not theirs."""
    wanted = list(dict.fromkeys(skill_ids))
    found = st.library.get_skills(wanted, user.username)
    if len(found) != len(wanted):
        raise _unprocessable("unknown skill; pick one from GET /skills")
    return found


def _agent_fields(st: AppState, user: Identity, body: AgentIn) -> dict[str, Any]:
    name = body.name.strip()
    if not AGENT_NAME.fullmatch(name):
        raise _unprocessable("an agent name has 1 to 40 letters, digits, spaces, dots, hyphens or underscores, "
                             "starting with a letter or digit")
    found = _owned_skills(st, user, [str(skill_id) for skill_id in body.skill_ids])
    role, rules, style = body.role.strip(), body.rules.strip(), body.style.strip()
    instructions = compose_instructions(name, role, rules, style)
    try:  # refuse now an agent that every run would refuse later
        build_profile({"id": "", "name": name, "instructions": instructions}, found)
    except ValueError as exc:
        raise _unprocessable(str(exc)) from exc
    return {"name": name, "description": body.description.strip(), "role": role, "rules": rules, "style": style,
            "instructions": instructions, "skill_ids": [skill["id"] for skill in found]}


_DUPLICATE_AGENT = "an agent with this name already exists; choose another name"


@app.get("/agents")
def list_agents(request: Request, user: User) -> list[dict[str, Any]]:
    return state(request).library.list_agents(user.username)


@app.post("/agents", status_code=status.HTTP_201_CREATED)
def create_agent(body: AgentIn, request: Request, user: User) -> dict[str, Any]:
    """Save a custom agent built from the agent builder's fields."""
    st = state(request)
    fields = _agent_fields(st, user, body)
    try:
        agent = st.library.create_agent(user.username, fields)
    except DuplicateAgentName as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, _DUPLICATE_AGENT) from exc
    except LimitReached as exc:
        raise _unprocessable("you already have the most custom agents ATHENA keeps; remove one first") from exc
    st.repo.audit(None, f"user:{user.username}", "agent_saved", {"agent_id": agent["id"], "created": True})
    return agent


@app.put("/agents/{agent_id}")
def update_agent(agent_id: uuid.UUID, body: AgentIn, request: Request, user: User) -> dict[str, Any]:
    st = state(request)
    if st.library.get_agent(str(agent_id), user.username) is None:
        raise _not_found("agent")
    fields = _agent_fields(st, user, body)
    try:
        agent = st.library.update_agent(str(agent_id), user.username, fields)
    except DuplicateAgentName as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, _DUPLICATE_AGENT) from exc
    if agent is None:
        raise _not_found("agent")
    st.repo.audit(None, f"user:{user.username}", "agent_saved", {"agent_id": agent["id"], "created": False})
    return agent


@app.delete("/agents/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_agent(agent_id: uuid.UUID, request: Request, user: User) -> Response:
    st = state(request)
    if not st.library.delete_agent(str(agent_id), user.username):
        raise _not_found("agent")
    st.repo.audit(None, f"user:{user.username}", "agent_removed", {"agent_id": str(agent_id)})
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _run_profile(st: AppState, body: RunCreate, user: Identity) -> dict[str, Any] | None:
    """The snapshot of the chosen agent and skills a new run keeps (the agent's skills, then the extra ones)."""
    agent = None
    skill_ids: list[str] = []
    if body.agent_id is not None:
        agent = st.library.get_agent(str(body.agent_id), user.username)
        if agent is None:
            raise _unprocessable("unknown agent; pick one from GET /agents")
        skill_ids.extend(agent["skill_ids"])
    skill_ids = list(dict.fromkeys([*skill_ids, *(str(skill_id) for skill_id in body.skill_ids)]))
    if len(skill_ids) > MAX_SKILLS_PER_RUN:
        raise _unprocessable(f"a run can use at most {MAX_SKILLS_PER_RUN} skills, the agent's included")
    try:
        return build_profile(agent, _owned_skills(st, user, skill_ids))
    except ValueError as exc:
        raise _unprocessable(str(exc)) from exc


# Runs -----------------------------------------------------------------------------------------------------
NO_VISION = "model_does_not_support_images"


def _image_error(code: str, message: str, status_code: int = status.HTTP_422_UNPROCESSABLE_ENTITY) -> HTTPException:
    return HTTPException(status_code, {"code": code, "message": message})


def _attachments(st: AppState, uploads: list[ImageIn], *, vision: bool, model: str) -> list[NewAttachment]:
    """Decode and normalize the request's images. Error details carry a code and never the image data."""
    if not uploads:
        return []
    if not vision:
        raise _image_error(NO_VISION, f"{model} cannot view images; pick a model with image support or remove them")
    if len(uploads) > st.settings.image_max_per_message:
        raise _image_error("too_many_images", f"attach at most {st.settings.image_max_per_message} images "
                           "to one message")
    limits = images.ImageLimits.from_settings(st.settings)
    found: list[NewAttachment] = []
    for number, upload in enumerate(uploads, start=1):
        try:
            normalized = images.normalize_image(images.decode_base64(upload.data_b64, limits), limits)
        except images.ImageRejected as exc:
            status_code = (status.HTTP_413_CONTENT_TOO_LARGE if exc.code == "image_too_large"
                           else status.HTTP_422_UNPROCESSABLE_ENTITY)
            prefix = f"image {number}: " if len(uploads) > 1 else ""
            raise _image_error(exc.code, f"{prefix}{exc.message}", status_code) from exc
        found.append((normalized, images.safe_filename(upload.filename)))
    return found


def _run_vision(st: AppState, run: dict[str, Any]) -> bool:
    """Whether the run's model can view images (a reply continues on the run's model)."""
    if run.get("connection_id"):
        connection = st.connections.get(str(run["connection_id"]))
        family = (connection or {}).get("family")
        return bool(family) and capabilities.supports_vision(family, run["provider"], run["model"])
    family = _SERVER_FAMILIES.get(run["provider"])
    return family is not None and capabilities.supports_vision(family, run["provider"], run["model"])


def _attachments_audit(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [attachment_view(row) for row in rows]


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
    resolved = _resolve_model(st, body, user)
    attachments = _attachments(st, body.images, vision=resolved.vision, model=resolved.model)
    agent_profile = _run_profile(st, body, user)
    try:
        run, created = st.repo.create_run(
            task=body.task,
            provider=resolved.provider,
            model=resolved.model,
            max_steps=body.max_steps or st.settings.max_steps,
            created_by=user.username,
            idempotency_key=f"{user.username}:{idempotency_key}" if idempotency_key else None,
            connection_id=resolved.connection_id,
            shared_model=resolved.shared_model,
            daily_limit=access.daily_limit(user, st.settings),
            reasoning_effort=resolved.reasoning_effort,
            agent_profile=agent_profile,
            attachments=attachments,
        )
    except QuotaExceeded as exc:
        raise _quota_error(st, user, exc) from exc
    run_id = str(run["id"])
    if not created:
        response.status_code = status.HTTP_200_OK
        return _summary(run)
    audit: dict[str, Any] = {"provider": resolved.provider}
    if attachments:
        audit["attachments"] = _attachments_audit(st.repo.list_attachments(run_id))
    st.repo.audit(run_id, f"user:{user.username}", "run_created", audit)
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
    detail["attachments"] = [attachment_view(row) for row in repo.list_attachments(str(run_id))]
    # What the reply bar may attach (a reply continues on the run's model).
    detail["image_input"] = {"vision": _run_vision(state(request), run),
                             "max_per_message": state(request).settings.image_max_per_message,
                             "max_bytes": state(request).settings.image_max_bytes}
    detail["events"] = [
        {"id": e["id"], "ts": e["ts"].isoformat(), "actor": e["actor"], "event": e["event"], "data": e["data"]}
        for e in repo.list_audit(str(run_id))
    ]
    return detail


@app.get("/runs/{run_id}/attachments/{attachment_id}")
def get_attachment(run_id: uuid.UUID, attachment_id: uuid.UUID, request: Request, user: User) -> Response:
    """An image attached to the run. Whoever may see the run may see its images; anything else is a 404."""
    repo = state(request).repo
    _visible_run(repo, str(run_id), user)
    row = repo.get_attachment(str(run_id), str(attachment_id))
    if row is None:
        raise _not_found("attachment")
    extension = "png" if row["media_type"] == "image/png" else "jpg"
    return Response(
        content=bytes(row["data"]),
        media_type=row["media_type"],
        headers={
            "X-Content-Type-Options": "nosniff",
            # The stored file name is shown as text in the console; the download name is fixed.
            "Content-Disposition": f'inline; filename="attachment-{str(attachment_id)[:8]}.{extension}"',
            "Cache-Control": "private, max-age=3600",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cross-Origin-Resource-Policy": "same-site",
            "ETag": f'"{row["sha256"]}"',
        },
    )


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
    attachments = _attachments(st, body.images, vision=_run_vision(st, run), model=run["model"])
    try:
        added = st.repo.add_reply(run_id=str(run_id), created_by=user.username, message=message,
                                  daily_limit=access.daily_limit(user, st.settings), attachments=attachments)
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