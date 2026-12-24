# Implementation Plan: public guest access, Google sign-in, shared free model, per-user privacy

Worktree: `C:\Users\Anuj Chaudhary\Desktop\workspace\ATHENA\.worktrees\public-guest-access` (branch
`feat/public-guest-access`, base `2d9072e`). Every path below is relative to the worktree. Relative paths in a
shell land in the parent workspace, so pass `cwd` or use absolute paths.

The work is split into four features (FEAT-001 to FEAT-004, files under `task-public-guest-access/`). Items 1-6
are FEAT-001, 7-9 FEAT-002, 10-14 FEAT-003, 15-19 FEAT-004.

## Decisions

### Open points from the brief

1. **Staying signed in after the Google ID token expires.** The console exchanges the Google ID token once for
   an ATHENA session. `POST /auth/google` verifies the ID token against Google's JWKS (RS256 only, `iss`
   `https://accounts.google.com` or `accounts.google.com`, `aud` = `ATHENA_GOOGLE_CLIENT_ID`, `exp`/`iat` with 60 s
   leeway) and returns an opaque ATHENA session token (random, stored as a SHA-256 hash in `user_sessions`,
   `ATHENA_SESSION_TTL_HOURS`, default 24). The console keeps that token in the server-side Streamlit session only,
   like the pasted token today. When the session token ends (24 h, or the tab closes) the console exchanges the
   current ID token again; that works for about an hour after the Google login. After that the console shows
   "Your Google sign-in has expired" with **Sign in with Google** (`st.login()`, Google re-uses the account, usually
   one click) and **Continue as guest** (`st.logout()`).
   Why: Streamlit never refreshes the ID token (it stores no refresh token), Streamlit cannot set our own cookie,
   and accepting expired ID tokens for 30 days would make a stolen ID token a 30-day credential. History is keyed
   to `google:<sub>`, so it survives the re-login and other devices.
2. **Where a visitor's own key is kept.** As a private provider connection: encrypted with the existing Fernet
   key in `provider_connections`, with a new `owner` column set to the visitor's username (`guest:<id>` or
   `google:<sub>`). The worker reads it by `connection_id` exactly as today, so a run on a guest's key resumes
   after a crash or restart even after the guest's tab is gone. The key is deleted with the guest's other data by
   the guest cleanup (decision 5). Signed-in users keep their keys until they remove them. Responses show only
   the existing last-four hint. Why: session-only storage would make durable runs fail on resume.
3. **Own-key runs and the daily limits.** They do not count. Limits apply only to runs on *shared models*: the
   server's built-in providers (`openai`/`anthropic`, which spend the owner's env keys in live mode) and
   connections an admin shared. Why: the limits protect the owner's free-tier quota and keys; a visitor's own key
   costs the owner nothing. A visitor over the limit can still run on their own key.
4. **The automatic `owner` sign-in and existing data.** The automatic sign-in is removed. The migrate job stops
   issuing the console token; if `/var/lib/athena-console/console.token` exists it revokes that exact token
   (`api_tokens.revoked_at`) and deletes the file. The ui service no longer mounts `athenaconsole` (the volume is
   kept, never deleted; migrate still mounts it for this one-time retirement). Visitors become guests. Existing
   rows are not changed or deleted: runs by `owner`, `alice`, `maya.chen`, `pytest-*` stay, visible to admins
   (and to whoever holds those users' CLI tokens); existing CLI tokens keep working; existing connections
   (`owner` NULL after the migration) become shared connections, which keeps today's behavior that every user can
   run on them. Why: nothing destructive, everything reversible, and the owner keeps all history as an admin.
5. **Guest cleanup.** Yes. A new `athena.cleanup.purge_guests` deletes everything a guest owns once the guest's
   session expired more than `ATHENA_GUEST_RETENTION_HOURS` (default 24) ago and none of the guest's runs is
   `queued` or `running`: LangGraph checkpoints (`PostgresSaver.delete_thread`), `audit_log`,
   `escalation_decisions`, `tool_executions`, `task_executions`, `tickets`, `notifications`, `runs`, the guest's
   private connections, preferences and sessions, and the guest's run summaries in Chroma memory. Expired Google
   session rows are deleted too (their users' data stays). It runs hourly as a Celery beat task embedded in the
   worker (`worker -B`), and on demand with `python -m athena.cli purge-guests` (worker container). Why: guest
   data is unreachable by its owner after the tab closes; keeping it a day lets an admin look at it.
6. **CLI roles and "users approve their own runs".** A `reviewer` CLI token is an admin: sees all runs, decides
   any run, manages shared connections and URL presets, no daily limit. This keeps every script and every
   integration fixture (`api` uses a reviewer token) working. A `requester` CLI token is an ordinary signed-in
   user without a daily limit: sees only its own runs, decides its own runs (new), adds private connections
   (new). `create-token` keeps its interface; usernames may no longer contain `:` so nobody can mint a
   `guest:`/`google:` identity.

### Other decisions this plan needed

7. **Identity namespaces.** `runs.created_by`, preferences and connection owners use one username string:
   CLI names as today, `guest:<uuid4 hex>`, `google:<sub>`. Admin = CLI `reviewer`, or a Google session whose
   `email_verified` is true and whose email (case-insensitive) is in `ATHENA_ADMIN_EMAILS`. Admin is computed on
   every request, so editing the list takes effect without re-login.
8. **Visibility and decisions.** `GET /runs` returns the caller's runs; admins get all runs unless they pass
   `mine=true` (default for admins stays "all", so existing reviewer scripts see what they saw). `GET /runs/{id}`
   and `POST /runs/{id}/decision` answer **404** for a run the caller may not see (the existing 403 test for a
   requester deciding someone else's run changes to 404 on purpose: it no longer reveals that the run exists).
   Deciding is allowed for the run's creator or an admin.
9. **Connections.** `GET /connections` returns the caller's private connections, plus shared ones for admins.
   Non-admins see shared models only through `GET /models` (no key hint, no URL). Verify/delete: owner of a
   private connection, or an admin for a shared one; otherwise 404. Creating a shared connection (`"shared": true`)
   needs an admin (403). Presets with an editable base URL (`kiro`, `ollama`, `custom`) are admin-only (403 for
   others, on test and create), because they make the server call addresses on the owner's host and LAN
   (`host.docker.internal`, `10.x`); a public visitor must not get that reach. Name uniqueness becomes per owner
   (`(coalesce(owner, ''), lower(name))`).
10. **Daily limit mechanics.** `ATHENA_GUEST_DAILY_RUNS=5`, `ATHENA_USER_DAILY_RUNS=20` (Google users; admins
    who are Google users included, the brief gives no exemption). The window is the UTC calendar day. A new
    `runs.shared_model` column marks counted runs. `Repository.create_run` returns an existing idempotent run
    before counting, then takes `pg_advisory_xact_lock` on the user and counts inside the insert transaction, so
    two concurrent requests cannot both pass. Over the limit: **429** with `Retry-After` (seconds to 00:00 UTC) and
    a message pointing to Google sign-in (guests, when Google is configured on the API) or to adding an own key.
    `GET /me` reports `quota: {limit, used, remaining, resets_at}` (null for CLI tokens).
11. **Known gap, documented, not solved:** a guest who reloads gets a new identity and a fresh 5 runs. Per-IP
    limits were rejected: behind Docker port mapping or a reverse proxy every visitor shares one address, so an
    IP bucket would cap the whole public site at 5 guest runs a day. The threat model records the residual risk
    and the mitigation: share only a free-tier key (the provider enforces its own free limits) and leave
    `OPENAI_API_KEY`/`ANTHROPIC_API_KEY` unset on a public site.
12. **Memory privacy.** `search_memory` is scoped to the run's creator: graph state gets `owner` (from
    `runs.created_by`), `finalize` stores `owner` in the Chroma metadata, and the tool queries with
    `where={"owner": owner}`. Without this, one user's run summaries reach another user's agents. Legacy memory
    entries (no `owner`) are no longer returned; runs checkpointed before this change (`owner` missing from state)
    search unfiltered, as before.
13. **Console sign-in surfaces.** Guests land on the home page with no prompt. A banner says runs disappear on
    reload and offers **Sign in with Google** when OAuth is configured. The pasted-token form survives for
    operators and the tests as a collapsed "Use an access token" expander in the account menu (same widget keys
    `sign_in_token` and `sign-in`). The Google buttons render only when the console's secrets have a complete
    `[auth]` section.
14. **Google OAuth config in Docker.** The ui service gets `ATHENA_GOOGLE_CLIENT_ID`,
    `ATHENA_GOOGLE_CLIENT_SECRET`, `ATHENA_AUTH_COOKIE_SECRET`, `ATHENA_AUTH_REDIRECT_URI` (default
    `http://localhost:${ATHENA_UI_PORT:-8501}/oauth2callback`). A new launcher `python -m athena.ui.launch` writes
    `~/.streamlit/secrets.toml` (mode 600, `expose_tokens = "id"`, Google `server_metadata_url`) when all four are
    set and the cookie secret has at least 32 characters, removes a stale file otherwise, then execs
    `streamlit run`. The api gets `ATHENA_GOOGLE_CLIENT_ID`, `ATHENA_GOOGLE_JWKS_URL` (default Google's certs URL;
    the integration test points it at a local fake) and `ATHENA_ADMIN_EMAILS`. `.streamlit/secrets.toml` is added
    to `.gitignore` and `.dockerignore` so a developer's local file never lands in git or the image.
15. **New dependencies.** `authlib==1.10.0` (Streamlit's `st.login()` needs Authlib >= 1.3.2) and
    `joserfc==1.8.0` (JWT/JWKS verification; Authlib's own JOSE dependency, already used by Streamlit's auth).
    Both are the latest releases on PyPI (checked 2026-12-24). joserfc 1.8.0 behavior was probed: `jwt.decode(token,
    KeySet, algorithms=["RS256"])` plus `jwt.JWTClaimsRegistry(leeway=60, iss={"essential": True, "values": [...]},
    aud={"essential": True, "value": client_id}, ...)`; expired -> `ExpiredTokenError`, wrong aud ->
    `InvalidClaimError`, bad signature -> `BadSignatureError`, unknown kid -> `InvalidKeyIdError`, garbage ->
    `DecodeError`, HS256 -> `UnsupportedAlgorithmError`; all subclass `joserfc.errors.JoseError`.
16. **Credentials in responses.** `POST /auth/guest` and `POST /auth/google` return the new session token once to
    the caller (the same way `create-token` prints a token once). Nothing else returns a credential, tokens are
    never logged or put in spans, and only hashes are stored.

## Testing against a second stack

The user's stack (project `athena`, ports 8000/8501/55432/16686) must keep running. Integration tests from the
worktree use a second project on other ports (checked free: 18000, 18501, 15432, 26686). Set the variables in the
same PowerShell call as the command, because each call may be a new shell:

```powershell
$env:COMPOSE_PROJECT_NAME='athena-guest'; $env:ATHENA_API_PORT='18000'; $env:ATHENA_UI_PORT='18501'; $env:ATHENA_PG_PORT='15432'; $env:ATHENA_JAEGER_PORT='26686'; docker compose up -d --build --wait
$env:COMPOSE_PROJECT_NAME='athena-guest'; $env:ATHENA_API_PORT='18000'; $env:ATHENA_UI_PORT='18501'; $env:ATHENA_PG_PORT='15432'; $env:ATHENA_JAEGER_PORT='26686'; uv run pytest tests/integration
```

`tests/support/stack.py` reads these variables and runs `docker compose` in the worktree, so `compose down/up` in
the escalation and crash tests hit `athena-guest` only. Both projects tag `athena:local`; that is harmless
because `pull_policy: build` rebuilds on every `up`. When done: same variables, `docker compose down` (never `-v`).

## Items

### FEAT-001 API access model (backend, unit tests)

- [ ] 1. Add the pinned dependencies and the settings.
      Add `"authlib==1.10.0"` and `"joserfc==1.8.0"` to `[project].dependencies` in alphabetical position and run
      `uv lock` (then `uv sync`). In `config.py`: remove `console_username`; keep `console_token_file` (comment:
      legacy file the migrate job retires); add `google_client_id: str = ""`,
      `google_jwks_url: str = "https://www.googleapis.com/oauth2/v3/certs"`, `admin_emails: str = ""` plus a
      method `admin_email_set() -> frozenset[str]` (split on commas, strip, lower, drop empties),
      `guest_daily_runs: int = Field(5, ge=0)`, `user_daily_runs: int = Field(20, ge=0)`,
      `session_ttl_hours: float = Field(24, gt=0, le=720)`, `guest_retention_hours: float = Field(24, ge=0)`.
      Files: pyproject.toml, uv.lock, src/athena/config.py
      Verify: `uv run pytest tests/unit/test_pins.py` passes; `uv run pytest tests/unit` passes (129 passed,
      1 skipped today).

- [ ] 2. Schema and repository.
      Append to `db.SCHEMA` (order matters; all idempotent): the `user_sessions` table
      (`token_hash text PRIMARY KEY, username text NOT NULL, kind text NOT NULL CHECK (kind IN ('guest','google')),
      email text, email_verified boolean NOT NULL DEFAULT false, display_name text NOT NULL DEFAULT '',
      created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL, revoked_at timestamptz`),
      indexes on `user_sessions (username)` and `(kind, expires_at)`;
      `ALTER TABLE runs ADD COLUMN IF NOT EXISTS shared_model boolean NOT NULL DEFAULT false`;
      `CREATE INDEX IF NOT EXISTS runs_created_by_idx ON runs (created_by, created_at DESC)`;
      `ALTER TABLE provider_connections ADD COLUMN IF NOT EXISTS owner text` (NULL = shared). Replace the
      existing statement that creates `provider_connections_name_key` with
      `DROP INDEX IF EXISTS provider_connections_name_key` followed by
      `CREATE UNIQUE INDEX IF NOT EXISTS provider_connections_owner_name_key ON provider_connections
      (coalesce(owner, ''), lower(name))`, both placed after the `owner` column is added.
      In `repository.py` add: `QuotaExceeded(Exception)` with `limit`, `used`; `create_session(*, kind, username,
      email, email_verified, display_name, ttl_hours) -> tuple[str, datetime]` (token `secrets.token_urlsafe(32)`,
      stores `hash_token`); `resolve_session(token)` (not revoked, `expires_at > now()`); `revoke_session(token)`;
      `revoke_token(token)` for CLI tokens; `count_shared_runs_today(username) -> int`
      (`created_at >= date_trunc('day', now(), 'UTC')`); `list_runs(statuses, limit, created_by=None)` (adds
      `created_by = %s` when given). Change `create_run` to take `shared_model: bool = False` and
      `daily_limit: int | None = None` and to run in one `conn.transaction()`: return the existing run for a
      repeated idempotency key first; when `shared_model and daily_limit is not None`, `SELECT
      pg_advisory_xact_lock(hashtextextended(%s, 0))` on `f"athena-quota:{created_by}"`, count today's shared runs
      and raise `QuotaExceeded` when `used >= daily_limit`; then insert (with `shared_model`). Keep every query
      parameterized.
      Files: src/athena/db.py, src/athena/repository.py
      Verify: `uv run pytest tests/unit` passes (SQL itself is exercised by the integration tests in item 15).

- [ ] 3. Identity, access policy and Google verification modules (new package `athena.auth`).
      `src/athena/auth/__init__.py` (docstring only). `src/athena/auth/identity.py`: `Identity` frozen dataclass
      (`username`, `kind: Literal["token","guest","google"]`, `role: str` = CLI role / `"guest"` / `"user"` /
      `"admin"`, `is_admin: bool`, `email: str | None = None`, `display_name: str = ""`); `from_token_row(row)`
      (admin when role is `reviewer`); `from_session_row(row, admin_emails)`; `is_admin_email(email, verified,
      admin_emails)`; `GUEST_PREFIX = "guest:"`, `GOOGLE_PREFIX = "google:"`, `new_guest_username()`;
      `USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,99}")` for CLI names; `can_see_run(identity, run)`;
      `daily_limit(identity, settings) -> int | None`; `quota_resets_at(now) -> datetime` (next 00:00 UTC);
      `limit_message(identity, limit, google_available) -> str`, for example "You have used today's 5 free runs on
      shared models. Sign in with Google for 20 a day, or add your own API key. The limit resets at 00:00 UTC."
      `src/athena/auth/google.py`: `GoogleIdentity(sub, email, email_verified, name)`, `InvalidIdToken(reason)`,
      `GoogleUnavailable`, `GOOGLE_ISSUERS`, and `GoogleVerifier(client_id, jwks_url, *, fetch=None,
      clock=time.time, timeout_s=10)`: caches the JWKS (`KeySet.import_key_set`) for the `Cache-Control: max-age`
      seconds (default 3600); on `InvalidKeyIdError` refetches once, at most once per 60 s; `verify(id_token)`
      rejects tokens over 8192 chars, decodes with `algorithms=["RS256"]`, validates with `JWTClaimsRegistry` as in
      decision 15 (`sub` essential), accepts `email_verified` as `True` or `"true"`, maps every `JoseError` to
      `InvalidIdToken` (reason `"expired"` for `ExpiredTokenError`, else `"invalid"`) and fetch failures to
      `GoogleUnavailable`. Default `fetch` uses `httpx2.get(jwks_url, timeout=timeout_s)`. Never log the token.
      Tests: new `tests/unit/test_google_auth.py` with locally generated `RSAKey.generate_key(2048, parameters=
      {"kid": ..., "alg": "RS256", "use": "sig"})` and an injected `fetch`: valid token -> identity; expired;
      wrong audience; bad signature (other key, same kid); wrong issuer; HS256 and garbage refused; unknown kid
      triggers exactly one refetch and then succeeds with a rotated key set; a second unknown kid inside 60 s does
      not refetch; fetch error -> `GoogleUnavailable`; plus `test_streamlit_login_dependencies_are_installed`
      (`streamlit.auth_util.is_authlib_installed()` is true and `authlib.integrations.starlette_client` imports).
      New `tests/unit/test_access.py`: `from_token_row` roles, `from_session_row` admin only with verified email
      in the list (case-insensitive), `can_see_run`, `daily_limit` (guest 5, google 20, token None),
      `quota_resets_at`, `USERNAME` rejects `guest:x` / `google:1` / empty.
      Files: src/athena/auth/__init__.py, src/athena/auth/identity.py, src/athena/auth/google.py,
      tests/unit/test_google_auth.py, tests/unit/test_access.py
      Verify: `uv run pytest tests/unit/test_google_auth.py tests/unit/test_access.py` passes.

- [ ] 4. Connection ownership in the store and the catalog flag.
      `catalog.ProviderPreset` gets a property `admin_only` = `base_url_editable`. `store.py`: add `owner` to
      `_PUBLIC`; `public_view` adds `"shared": row["owner"] is None`; replace `list()` with
      `list_visible(username, include_shared)` (`owner = %s OR (%s AND owner IS NULL)`) and add
      `list_runnable(username)` (own + shared, for `/models`), `get_usable(connection_id, username)` (own or
      shared), `get_manageable(connection_id, username, is_admin)` (own, or shared when admin); `create(...,
      owner: str | None)`. `credentials()` and `delete()` stay as they are (the worker and the API's checks use
      them).
      Files: src/athena/connections/catalog.py, src/athena/connections/store.py
      Verify: `uv run pytest tests/unit/test_connections.py` passes.

- [ ] 5. API: authentication, sessions, visibility, decisions, connections, quotas.
      In `api.py`: build `GoogleVerifier` in `lifespan` when `settings.google_client_id` is set (else None) and keep
      it on `AppState`. Replace `User`/`current_user`/`reviewer` with `current_user -> Identity` that resolves a
      CLI token first (`resolve_token`), then a session (`resolve_session`), else 401. New endpoints:
      `POST /auth/guest` (no auth; session kind guest, `new_guest_username()`; returns `{"token", "expires_at"}`;
      audit `guest_session_started` without the token); `POST /auth/google` (body `{"id_token": SecretStr,
      max_length 8192}`, `extra="forbid"`; 503 "Google sign-in is not configured on this server" without a
      verifier; `InvalidIdToken` -> 401 with detail "the Google sign-in has expired; sign in again" or "the Google
      ID token is not valid"; `GoogleUnavailable` -> 503; creates a google session for `google:<sub>` with email,
      `email_verified`, name; returns `{"token", "expires_at"}`); `DELETE /auth/session` (revokes the caller's
      session; a no-op 204 for CLI tokens). `GET /me` returns `username`, `display_name`, `kind`, `role`,
      `is_admin`, `can_review` (= `is_admin`, kept for clients), `preferences`, `quota` (`{limit, used, remaining,
      resets_at}` or null). `GET /runs` gets `mine: bool = False`; filter `created_by` unless admin and not mine.
      `GET /runs/{id}` and `POST /runs/{id}/decision`: 404 when `not can_see_run` (decision now uses
      `current_user`). `_summary` adds `shared_model`. `ConnectionIn` gets `shared: bool = False`.
      `/connections/test` and `POST /connections`: any user; 403 "only admins can connect providers at a custom
      URL" for `admin_only` presets and 403 "only admins can share a connection" for `shared` without admin, both
      checked before probing; create passes `owner=None if body.shared else user.username`. `GET /connections` ->
      `list_visible(user.username, user.is_admin)`. Verify/delete use `get_manageable`, 404 otherwise.
      `/providers` adds `admin_only`. `/models`: server options get `"shared": True`; connection options come from
      `list_runnable(user.username)` and carry `"shared"`; non-admins see no key hint there (options never had
      one). `_resolve_model(st, body, user)` uses `get_usable` (missing or foreign -> the existing 422 "that
      provider connection does not exist") and returns `(provider, model, connection_id, shared_model)` with
      `shared_model = connection is None or connection["shared"]`. `create_run` passes `shared_model` and
      `daily_limit(user, settings)`; `QuotaExceeded` -> 429 with `limit_message(...)` and `Retry-After`. Update the
      module docstring to describe the new access model. Keep `api.py` under 800 lines; put helpers in
      `athena.auth.identity` rather than in the module.
      Files: src/athena/api.py
      Verify: `uv run pytest tests/unit` passes and `uv run python -m compileall -q src/athena` exits 0.

- [ ] 6. CLI and the retired console token.
      Rewrite `console_token.py` as the retirement helper: keep `read_token(path)`; replace `ensure_console_token`,
      `_write_private`, `CONSOLE_ROLE` and `TokenStore` with a `TokenRevoker` protocol (`revoke_token(token)`) and
      `retire_console_token(store, path) -> bool` (missing or empty file -> False; else revoke that token, delete
      the file, True). In `cli.py`: `_migrate` calls `_retire_console_token(settings)` instead of
      `_ensure_console_token` and logs "retired the console's automatic sign-in token"; `create-token` validates
      `--username` with `identity.USERNAME` (exit code 2 and a message on stderr for invalid names). Item 8 adds the
      `purge-guests` command. Rewrite `tests/unit/test_console_token.py` for `retire_console_token` (revokes and
      deletes; missing file and empty file are no-ops; the revoked token is the one in the file) and add a CLI test
      that `main(["create-token", "--username", "guest:x", "--role", "reviewer"])` exits 2 without touching the
      database (monkeypatch `create_pool` to fail if called).
      Files: src/athena/console_token.py, src/athena/cli.py, tests/unit/test_console_token.py
      Verify: `uv run pytest tests/unit` passes.

### FEAT-002 Worker: memory privacy and guest cleanup

- [ ] 7. Scope long-term memory to the run's creator.
      `graph/state.py`: add `owner: str | None` to `AthenaState`; `initial_state(..., owner: str | None = None)`.
      `runner.py`: pass `owner=run["created_by"]`. `tools/base.py`: `ToolContext` gets `owner: str | None = None`
      (last field); `SearchBackend.search_memory(self, query: str, owner: str | None = None)`.
      `tools/executor.py`: `ToolExecutor.execute(run_id, call, tool, owner: str | None = None)` passes `owner` into
      `_execute_once` and both executors' `ToolContext`. `tools/definitions.py`: `SearchMemory.run` calls
      `ctx.search.search_memory(args.query, owner=ctx.owner)`. `graph/nodes.py`: `tools` passes
      `owner=state.get("owner")`; `finalize` adds `"owner"` to the metadata only when it is set (Chroma metadata
      values cannot be None). `memory.py`: `search_memory(query, owner=None)` passes `where={"owner": owner}` when
      owner is set; add `forget_runs(run_ids)` (`collection.delete(ids=...)`, no-op for an empty list).
      `tests/support/scenario.py`: `FakeSearch.search_memory(self, query, owner=None)` and record the owner it
      was called with. Add a unit test in `tests/unit/test_state_machine.py` that a run started with
      `owner="alice"` calls `search_memory` with `owner="alice"`, and one in a new `tests/unit/test_memory.py` that
      `ChromaMemory.search_memory` passes the `where` filter (fake collection object injected into
      `_collections`, no Chroma server).
      Files: src/athena/graph/state.py, src/athena/graph/nodes.py, src/athena/runner.py, src/athena/tools/base.py,
      src/athena/tools/executor.py, src/athena/tools/definitions.py, src/athena/memory.py,
      tests/support/scenario.py, tests/unit/test_state_machine.py, tests/unit/test_memory.py
      Verify: `uv run pytest tests/unit` passes, including test_provider_parity.py (replay ignores tool results).

- [ ] 8. Guest cleanup module, worker task and CLI command.
      New `src/athena/cleanup.py`: `PurgeResult(guests, runs)` and `purge_guests(settings, pool, memory, *,
      batch=200) -> PurgeResult` as in decision 5: select guest usernames whose newest session `expires_at` is
      older than `now() - guest_retention_hours` and that have no run in `('queued','running')`; for each batch,
      call `PostgresSaver(pool).delete_thread(run_id)` per run, then in one transaction delete from `audit_log`,
      `escalation_decisions`, `tool_executions`, `task_executions`, `tickets`, `notifications` (`run_id = ANY(%s)`),
      `runs`, `provider_connections WHERE owner = ANY(%s)`, `user_preferences`, `user_sessions`; then
      `memory.forget_runs(ids)` (log and continue on `TransientToolError`; owner-scoped entries are invisible to
      others anyway). Also delete google `user_sessions` rows expired longer than the retention. Log counts only.
      `queue.py`: `PURGE_GUESTS = "athena.purge_guests"`. `worker.py`: task `purge_guests_task` with that name
      using `runtime()`; `celery_app.conf.beat_schedule = {"purge-guests": {"task": PURGE_GUESTS, "schedule":
      3600.0}}`. `cli.py`: `purge-guests` command (pool + `ChromaMemory`, prints `purged N guests, M runs`).
      `docker-compose.yml` worker command: add `"-B", "--schedule=/tmp/celerybeat-schedule"` (`/app` is not
      writable by the `athena` user).
      Files: src/athena/cleanup.py, src/athena/queue.py, src/athena/worker.py, src/athena/cli.py,
      docker-compose.yml
      Verify: `uv run pytest tests/unit` passes; `uv run python -m compileall -q src/athena` exits 0. The purge is
      exercised against PostgreSQL in item 15.

- [ ] 9. Unit test for the purge selection rules that need no database: factor the cutoff computation and the
      "skip if active" rule into small pure helpers in `cleanup.py` (`retention_cutoff(now, hours)`,
      `ACTIVE_STATUSES`) and test them in `tests/unit/test_cleanup.py`.
      Files: src/athena/cleanup.py, tests/unit/test_cleanup.py
      Verify: `uv run pytest tests/unit/test_cleanup.py` passes.

### FEAT-003 Console, launcher and Compose

- [ ] 10. API client and session state.
      `ui/client.py`: `AthenaApi(token: str | None, ...)` sends `Authorization` only with a token; add
      `start_guest()` (`POST /auth/guest`), `sign_in_google(id_token)` (`POST /auth/google`), `end_session()`
      (`DELETE /auth/session`, tolerate 204); `runs(limit=500, mine=False)` adds `mine=true` when set;
      `create_connection(..., shared=False)` sends `shared`. `ui/session.py`: drop the automatic sign-in
      (`CONSOLE_TOKEN_ENV`, `automatic_sign_in*`, `is_automatic`, the `console_token` import); add `GOOGLE_EXPIRED`
      marker, `google_configured()` (a complete `[auth]` section in `st.secrets`: `client_id`, `client_secret`,
      `cookie_secret`, `redirect_uri`, `server_metadata_url`; any exception reading secrets -> False),
      `google_logged_in()` (`st.user.get("is_logged_in")`), `start() -> str | None` (Google logged in: exchange
      `st.user.tokens.get("id")`; 401 -> `GOOGLE_EXPIRED`; no id token -> a problem message; otherwise start a
      guest session; returns an error message or None), `sign_in(token)` (pasted access token, as today, kind from
      `/me`), `kind()`, `is_guest()`, `is_admin()`, `can_decide(run)`, `quota()`, `refresh_user()` (re-read
      `/me`), `sign_out(notice)` (calls `end_session()`, clears state; Google users also call `st.logout()`).
      `handle_api_error`: 401 -> `sign_out("Your session ended.")` + rerun; 429 -> `st.warning(exc.detail)`; 403 ->
      "You are not allowed to do this."
      Files: src/athena/ui/client.py, src/athena/ui/session.py
      Verify: `uv run pytest tests/unit` passes.

- [ ] 11. Sign-in surfaces and the entry gate.
      `ui/sign_in.py`: keep `render_unavailable`; remove `render` and `TOKEN_COMMAND`; add
      `render_google_expired()` (card: "Your Google sign-in has expired", buttons `google-sign-in-again` ->
      `st.login()` and `continue-as-guest` -> `st.logout()`), `google_button(key)` (renders only when
      `session.google_configured()`; calls `st.login()`), `token_form()` (expander "Use an access token" with
      `st.form("sign_in_form")`, `st.text_input(key="sign_in_token", type="password")`,
      `st.form_submit_button(key="sign-in")`, errors as today), and `guest_banner()` ("You're using ATHENA as a
      guest. Your runs disappear when you reload or close this tab." plus "Sign in with Google to keep your history"
      and `google_button("google-sign-in")` when configured). `ui/app.py`: when not signed in, call
      `session.start()`; `GOOGLE_EXPIRED` -> `render_google_expired()` + stop; another problem ->
      `render_unavailable(problem)` + stop; then `page.run()`.
      Files: src/athena/ui/sign_in.py, src/athena/ui/app.py
      Verify: `uv run pytest tests/unit` passes.

- [ ] 12. Pages, sidebar, settings and connections UI.
      `ui/chat.py`: sidebar takes runs fetched by the pages; admins get a `history_scope` segmented control
      ("Mine"/"Everyone", default Mine) whose value the pages pass as `mine`; account menu: guests -> label "Guest",
      `google_button("account-google-sign-in")`, Settings, "Your API keys", `sign_in.token_form()`; Google users ->
      name or email, Sign out (`sign-out`); token users -> username, Sign out (`sign-out`) back to a new guest
      session with the notice "You are signed out." Settings Account tab describes the three kinds and the role
      (Admin, Signed in with Google, Guest, Access token: Reviewer/Requester) and, for guests, that history ends with
      the tab. `views/home.py`: fetch runs with `mine` (non-admins: always own), show `session.pop_notice()` as
      `st.info`, `sign_in.guest_banner()` for guests, a quota caption from `session.quota()` ("3 of 5 free runs left
      today. Runs on your own API key are not limited."), the "waiting for your review" button for every user
      (own waiting runs), after a run is created call `session.refresh_user()`; a 429 shows the API's message.
      `views/run.py`: Approve/Reject when `session.can_decide(detail)`; otherwise the info "Only the person who
      started this run or an admin can approve or reject." Show "You" instead of `created_by` when it is the
      caller. `ui/connections_ui.py`: everyone can add a connection; tiles for `admin_only` presets only for
      admins; admins get `st.toggle("Share with everyone as a free model", key="conn_shared")` and two sections
      ("Shared with everyone", "Your API keys"); `_save` sends `shared`; remove "Only reviewers can add..." text.
      `ui/format.py`: `model_label` appends " (shared)" for `source == "connection"` options with `shared` true
      (existing assertions in tests/unit/test_console_format.py must keep passing).
      Files: src/athena/ui/chat.py, src/athena/ui/views/home.py, src/athena/ui/views/run.py,
      src/athena/ui/connections_ui.py, src/athena/ui/format.py, tests/unit/test_console_format.py
      Verify: `uv run pytest tests/unit` passes.

- [ ] 13. Launcher, Compose, ignore files.
      New `src/athena/ui/launch.py`: `AUTH_ENV` mapping, `auth_secrets_toml(env) -> str | None` (all four set and
      cookie secret >= 32 chars; values escaped with `json.dumps`; includes `server_metadata_url =
      "https://accounts.google.com/.well-known/openid-configuration"` and `expose_tokens = "id"`; logs which
      variable is missing, never a value), `write_auth_secrets(env, path) -> bool` (atomic, mode 600, removes a
      stale file when unconfigured), `main(argv)` writes `Path.home() / ".streamlit" / "secrets.toml"` and
      `os.execvp(sys.executable, [sys.executable, "-m", "streamlit", "run", *argv])`. Unit tests in
      `tests/unit/test_ui_launch.py` (complete env -> TOML that `tomllib` parses with the expected `[auth]` keys;
      any missing or a short cookie secret -> None and the file is removed; POSIX mode test skipped on Windows).
      `docker-compose.yml`: x-athena-env adds `ATHENA_GOOGLE_CLIENT_ID: ${ATHENA_GOOGLE_CLIENT_ID:-}`,
      `ATHENA_GOOGLE_JWKS_URL: ${ATHENA_GOOGLE_JWKS_URL:-https://www.googleapis.com/oauth2/v3/certs}`,
      `ATHENA_ADMIN_EMAILS: ${ATHENA_ADMIN_EMAILS:-}`, `ATHENA_GUEST_DAILY_RUNS: ${ATHENA_GUEST_DAILY_RUNS:-5}`,
      `ATHENA_USER_DAILY_RUNS: ${ATHENA_USER_DAILY_RUNS:-20}`; migrate drops `ATHENA_CONSOLE_USERNAME` and keeps
      the `athenaconsole` mount (comment: only to retire the old automatic sign-in token); ui drops the
      `athenaconsole` mount and `ATHENA_CONSOLE_TOKEN_FILE`, adds `ATHENA_GOOGLE_CLIENT_ID`,
      `ATHENA_GOOGLE_CLIENT_SECRET: ${ATHENA_GOOGLE_CLIENT_SECRET:-}`, `ATHENA_AUTH_COOKIE_SECRET:
      ${ATHENA_AUTH_COOKIE_SECRET:-}`, `ATHENA_AUTH_REDIRECT_URI:
      ${ATHENA_AUTH_REDIRECT_URI:-http://localhost:${ATHENA_UI_PORT:-8501}/oauth2callback}`, and its command
      becomes `["python", "-m", "athena.ui.launch", "src/athena/ui/app.py", "--server.port=8501", ...same flags]`.
      Update the header comments (no automatic owner sign-in). Every port stays on 127.0.0.1. `.gitignore` and
      `.dockerignore`: add `.streamlit/secrets.toml`.
      Files: src/athena/ui/launch.py, tests/unit/test_ui_launch.py, docker-compose.yml, .gitignore, .dockerignore
      Verify: `uv run pytest tests/unit` passes; `docker compose config --quiet` exits 0; `uv run pytest
      tests/unit/test_pins.py` still passes.

- [ ] 14. Console integration tests and the shared helper; first run on the second stack.
      New `tests/support/console.py`: `UI_SCRIPT`, `HOME_HEADING`, `open_console(token=None, *, secrets=None,
      timeout=30) -> AppTest` (sets `ATHENA_API_URL`, applies `secrets` to `at.secrets`, runs, asserts no
      exception and the home heading; with a token fills `sign_in_token`, clicks `sign-in`, asserts the heading
      again). Use it in `tests/integration/test_console.py`, `test_escalation.py` (`decide_in_ui`) and
      `test_connections_api.py` (console test). Rewrite on purpose: `test_sign_in_rejects_a_bad_token_and_signs_out`
      (opens as guest with the banner and no token prompt; bad token -> "not accepted"; good token -> account menu
      shows the name; sign out -> guest again with the "signed out" info); replace
      `test_requesters_see_runs_but_cannot_decide` with `test_users_see_and_decide_only_their_own_runs` (requester
      starts a run, sees Approve/Reject on it and decides it; a reviewer's run is not in the requester's sidebar and
      opening `?id=` shows not found). New: `test_guest_starts_and_approves_their_own_run` (no token; suggestion
      `suggest-sample`; read the guest token from `at.session_state["athena_token"]` to poll with `stack.Api`;
      Refresh shows the review bar; approve through the confirmation dialog; the run completes; `created_by` starts
      with `guest:`) and `test_google_button_is_hidden_until_oauth_is_configured` (no button keys
      `google-sign-in`/`account-google-sign-in` without secrets; both present with a complete `secrets={"auth":
      {...}}`). Bring up the second stack (see "Testing against a second stack") and run
      `tests/integration/test_console.py`.
      Files: tests/support/console.py, tests/integration/test_console.py, tests/integration/test_escalation.py,
      tests/integration/test_connections_api.py
      Verify: second stack up healthy; `uv run pytest tests/integration/test_console.py` passes against it.

### FEAT-004 Access integration tests, docs, full verification

- [ ] 15. API access integration tests.
      `tests/support/stack.py`: `start_guest() -> str` (POST /auth/guest), `insert_session(db, username, kind,
      email=None, email_verified=False) -> str` (inserts a `user_sessions` row with `Repository.hash_token`,
      expires in 1 h), `encrypt_in_api(plaintext)` (moved from test_connections_api.py), and `Api` accepting any
      token. New `tests/support/fake_google.py`: a JWKS server on 127.0.0.1 (reached as `host.docker.internal`) plus
      `sign(claims)` with a generated RSA key. New `tests/integration/test_access.py`:
      guest session -> `/me` kind guest with quota 5; two guests and a requester cannot list, GET (404) or decide
      (404) each other's runs; a reviewer sees all with `GET /runs` and only its own with `mine=true`; a guest
      decides its own run (202); private connection inserted for guest A (via SQL + `encrypt_in_api`, preset
      `custom`, FakeProvider URL) is absent from guest B's `/connections` and `/models`, B gets 422 running on it and
      404 deleting it; a shared connection made by the reviewer appears in a guest's `/models` with `shared` and not
      in its `/connections`; a guest gets 403 on `/connections/test` with preset `custom` and on `shared: true`;
      guest daily limit (5 unrecorded tasks -> the 6th is 429 with `Retry-After`; a run on the guest's own
      connection still gets 201 and completes on FakeProvider); signed-in limit (inserted google session plus 19
      inserted `shared_model` runs dated now, status `failed` -> one more 201, the next 429); `/auth/google` is 503
      while unconfigured; end to end with the fake JWKS (restart `api` with `ATHENA_GOOGLE_CLIENT_ID`,
      `ATHENA_GOOGLE_JWKS_URL`, `ATHENA_ADMIN_EMAILS` via `stack.compose("up", "-d", "--wait", "api", env=...)`,
      restore with empty values in `finally`): valid token -> session and `/me` kind google, expired / wrong
      audience / bad signature -> 401, an admin email sees all runs; guest cleanup: an expired guest (session
      expired 3 days ago, a completed run with an audit row and preferences) is removed by
      `stack.compose("exec", "-T", "worker", "python", "-m", "athena.cli", "purge-guests")` while a current guest's
      run and an expired guest with a `running` run remain (set that run to `failed` in `finally`).
      Files: tests/support/stack.py, tests/support/fake_google.py, tests/integration/test_access.py,
      tests/integration/test_connections_api.py
      Verify: `uv run pytest tests/integration/test_access.py` passes against the second stack.

- [ ] 16. Update the integration tests whose behavior changed on purpose.
      `test_escalation.py::test_requesters_cannot_decide` -> `test_others_cannot_decide_a_run`: the requester gets
      404 (was 403); the rest unchanged. `test_connections_api.py::test_only_reviewers_manage_connections` ->
      `test_only_admins_share_connections_or_use_custom_urls`: requester `POST /connections` with `custom` -> 403,
      `POST /connections/test` with `custom` -> 403, `shared: true` with `groq` -> 403 (refused before probing, so
      no call to Groq), `/models` and `/providers` 200 with `admin_only` flags. Leave every other test as it is.
      Files: tests/integration/test_escalation.py, tests/integration/test_connections_api.py
      Verify: `uv run pytest tests/integration` passes against the second stack.

- [ ] 17. Documentation and `.env.example`.
      README.md: Setup (open the console and you are a guest; no token), a new "Access" section (guests, Google
      sign-in, admins, daily limits, own keys, privacy, guest cleanup, access tokens for scripts), "Configure Google
      sign-in" (create an OAuth client of type Web application in Google Cloud Console, authorized redirect URI
      `http://localhost:8501/oauth2callback`, put the four `ATHENA_GOOGLE_*`/`ATHENA_AUTH_*` values and
      `ATHENA_ADMIN_EMAILS` in `.env`, `docker compose up -d`; generate the cookie secret with
      `python -c "import secrets; print(secrets.token_urlsafe(48))"`), "Share a free model" (sign in as admin,
      Settings > API connections > Groq or OpenRouter, paste the free-tier key, Verify, turn on "Share with everyone
      as a free model", Save), updated API connections text (everyone adds private keys; custom-URL presets are
      admin-only), endpoint list (`/auth/*`, `mine`, `shared`, 404 and 429 rules), Running-the-checks rows,
      Configuration table (new variables, `ATHENA_CONSOLE_USERNAME` removed), Assumptions 3, 16, 20 rewritten, pins
      table (authlib 1.10.0, joserfc 1.8.0), test count from the final run. docs/design.md: §3 Persistence adds
      `user_sessions`, `runs.shared_model`, `provider_connections.owner`, memory `owner`; a new §8 "Access model"
      (identities, sessions and expiry, visibility, decisions, quotas, cleanup). docs/threat-model.md: trust
      boundaries for anonymous visitors, guest sessions, Google ID tokens; LLM02 (per-user runs, memory scoping,
      key hints only to the owner); LLM06 (daily limits and the reload gap from decision 11); API connections
      (custom URLs admin-only; visitor keys private and encrypted); remove the residual risk "any authenticated
      user can read every run". docs/ui.md: layout and Settings tables (guest banner, account menu, history scope
      for admins, Share toggle), the sign-in paragraph, drop the obsolete Sign-in screenshot cell (keep the file).
      `.env.example`: the new variables with comments, none with real values.
      Files: README.md, docs/design.md, docs/threat-model.md, docs/ui.md, .env.example
      Verify: `uv run pytest tests/unit` passes (docs are not tested; re-read each changed section once).

- [ ] 18. Full verification on the second stack, then stop it.
      With the second-stack variables: `docker compose up -d --build --wait`, `uv run pytest tests/unit`,
      `uv run pytest tests/integration`; record both summaries in FEAT-004 `findings`; then `docker compose down`
      (no `-v`) with the same variables.
      Files: none
      Verify: both test commands pass; `docker compose ls` shows `athena` still running and `athena-guest` gone.

- [ ] 19. Back up the user's database before the merge step rebuilds their stack.
      Read-only, from the main checkout: `docker exec athena-postgres-1 pg_dump -U athena -d athena -Fc -f
      /tmp/athena-pre-guest-access.dump`, then `docker cp athena-postgres-1:/tmp/athena-pre-guest-access.dump
      "C:\Users\Anuj Chaudhary\Desktop\workspace\ATHENA\.scratch\athena-pre-guest-access.dump"` (`.scratch/` is
      git-ignored). Record the path in FEAT-004 `findings`.
      Files: none
      Verify: the dump file exists and is larger than 0 bytes.

## Digest

Verified during planning: `uv run pytest tests/unit` in the worktree -> 129 passed, 1 skipped
(`test_console_token.py:68`, POSIX modes). Integration tests were not run (they would touch the user's running
stack). The user's DB today: 0 provider connections; runs by `pytest-*` (143), `maya.chen` (10), `ui-smoke` (3),
`alice` (2), others; one live `owner` reviewer token (the console's). Docker volumes `athena_*` exist; ports 18000,
18501, 15432, 26686 are free. AppTest probe: widgets inside a sidebar popover > expander > form are reachable by
key; `at.secrets["auth"] = {...}` makes `st.secrets.get("auth")` return the section.

| File | Block to change | Covered by |
| --- | --- | --- |
| pyproject.toml | `[project].dependencies` list (pinned `==`) | tests/unit/test_pins.py |
| src/athena/config.py | `Settings`: UI block `console_username` (line ~77), `console_token_file`; add access fields after "API connections" block | unit suite (Settings constructed in test_connections.py) |
| src/athena/db.py | `SCHEMA` list; the statement `CREATE UNIQUE INDEX IF NOT EXISTS provider_connections_name_key ...` and the three `runs` ALTERs at the end | integration suite |
| src/athena/repository.py | `create_run` (keyword args, `INSERT ... ON CONFLICT (idempotency_key) DO NOTHING RETURNING *`), `list_runs(statuses, limit)`, API tokens block (`hash_token`, `create_token`, `resolve_token`) | integration suite |
| src/athena/auth/*.py (new) | `Identity`, policy helpers, `GoogleVerifier` | tests/unit/test_google_auth.py, tests/unit/test_access.py (new) |
| src/athena/connections/catalog.py | `ProviderPreset` dataclass (`base_url_editable`) | tests/unit/test_connections.py |
| src/athena/connections/store.py | `_PUBLIC`, `public_view`, `ConnectionStore.list/get/create` | tests/integration/test_connections_api.py, test_access.py |
| src/athena/api.py | `AppState`, `lifespan`, `User`/`current_user`/`reviewer` (lines ~73-92), `ConnectionIn`, `_summary`, `/me`, `_connection_models`, `_resolve_model`, `/providers`, `/connections*`, `create_run`, `list_runs`, `get_run`, `decide` | integration suite |
| src/athena/console_token.py | whole module (`read_token`, `_write_private`, `ensure_console_token`) | tests/unit/test_console_token.py (rewritten) |
| src/athena/cli.py | `_migrate`, `_ensure_console_token`, `_create_token`, `main` subparsers | tests/unit/test_console_token.py (CLI case) |
| src/athena/graph/state.py, graph/nodes.py, runner.py | `AthenaState`, `initial_state`; `Nodes.tools` (`self.deps.executor.execute(state["run_id"], call, tool)`), `Nodes.finalize` metadata; `RunAdvancer._advance_locked` `initial_state(...)` call | tests/unit/test_state_machine.py, test_provider_parity.py |
| src/athena/tools/base.py, executor.py, definitions.py | `ToolContext`, `SearchBackend`; `ToolExecutor.execute`, both `_execute_once` `ToolContext(...)` builds; `SearchMemory.run` | tests/unit/test_tools_and_safety.py, test_state_machine.py |
| src/athena/memory.py | `ChromaMemory.search_memory`, add `forget_runs` | tests/unit/test_memory.py (new) |
| src/athena/cleanup.py (new), queue.py, worker.py | constants; Celery app config and tasks | tests/unit/test_cleanup.py (new), test_access.py |
| src/athena/ui/client.py, session.py, sign_in.py, app.py | `AthenaApi.__init__`, `runs`, `create_connection`; session token/user keys and automatic sign-in functions; `render`/`TOKEN_COMMAND`; the sign-in gate at the end of app.py | tests/integration/test_console.py |
| src/athena/ui/chat.py, views/home.py, views/run.py, connections_ui.py, format.py | `sidebar`, `_account_menu`, `settings_dialog` Account tab; home `start()` and hero; run review bar `if session.can_review()`; `render()` `can_manage`; `model_label` | tests/integration/test_console.py, test_connections_api.py, tests/unit/test_console_format.py |
| src/athena/ui/launch.py (new) | launcher | tests/unit/test_ui_launch.py (new) |
| docker-compose.yml | `x-athena-env`, `migrate`, `worker.command`, `ui` | `docker compose config --quiet`, integration suite |
| .gitignore, .dockerignore | add `.streamlit/secrets.toml` | none |
| tests/support/stack.py, console.py (new), fake_google.py (new), scenario.py | `Api`, `create_token`; `FakeSearch.search_memory` | integration and unit suites |
| tests/integration/test_console.py, test_escalation.py, test_connections_api.py, test_access.py (new) | `console()` helper, sign-in and requester tests; `decide_in_ui`, `test_requesters_cannot_decide`; `test_only_reviewers_manage_connections`, console test sign-in, `_encrypt_in_api` | themselves |
| README.md, docs/design.md, docs/threat-model.md, docs/ui.md, .env.example | sections listed in item 17 | none |

Build/test commands (from README and pyproject): `uv run pytest tests/unit`; integration needs
`docker compose up -d --build --wait` (replay mode by default) then `uv run pytest tests/integration`. PowerShell 5.1
strips quotes from inline `python -c`: put check scripts in files.
