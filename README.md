# ATHENA

ATHENA is a multi-agent orchestration system for incident operations. A supervisor agent delegates research to a
read-only researcher and actions to an operator; every action that changes something outside the run waits for a
human reviewer. Runs are LangGraph state machines checkpointed in PostgreSQL, executed by Celery workers, and they
survive worker crashes and full restarts without repeating side effects.

Stack: Python 3.14, LangGraph 1.3 (`StateGraph`, `interrupt()`, `Command(resume=...)`, `PostgresSaver`), OpenAI
Responses API and Anthropic Messages API behind one provider interface, PostgreSQL 18, ChromaDB 1.5, Redis 8 and
Celery 5.7, FastAPI, Streamlit, OpenTelemetry with Jaeger. Visitors use the console as guests or sign in with Google,
and see only their own runs ([Access](#access)). Anyone can add their own provider keys (OpenRouter, Groq, Mistral and
other OpenAI-compatible servers) from the console; see [API connections](#api-connections).

* Design (state machine, persistence, crash safety): [docs/design.md](docs/design.md)
* Threat review against the OWASP Top 10 for LLM Applications: [docs/threat-model.md](docs/threat-model.md)
* Verification output from a fresh clone: [docs/verification.md](docs/verification.md)

## Contents

1. [What the agents do](#what-the-agents-do)
2. [Architecture](#architecture)
3. [State machine](#state-machine)
4. [Setup](#setup)
5. [Running the checks](#running-the-checks)
6. [Recorded LLM responses](#recorded-llm-responses)
7. [Configuration](#configuration)
8. [Assumptions](#assumptions)
9. [Dependency pins and API verification](#dependency-pins-and-api-verification)
10. [Repository layout](#repository-layout)

## What the agents do

| Agent | Job | Tools | Side effects |
| --- | --- | --- | --- |
| supervisor | Plans, delegates one step at a time, writes the final answer | `delegate`, `finish` (handled by the graph) | none |
| researcher | Finds facts | `search_knowledge_base` (runbooks in ChromaDB), `search_memory` (summaries of past runs) | none |
| operator | Acts on the findings | `create_ticket`, `send_notification` | yes, both need approval |

Escalation to a human happens in exactly three cases: an agent proposes a side-effecting call; the run spends
its step budget (12 LLM calls per approval window); or the active agent produces two invalid turns in a row.
Approve continues the run, reject stops it. Details: [docs/design.md §2.5](docs/design.md).

## Architecture

```mermaid
flowchart LR
    UI[Streamlit console] -->|HTTP + bearer token| API[FastAPI]
    API -->|runs, decisions, audit| PG[(PostgreSQL)]
    API -->|advance_run| R[(Redis broker)]
    R --> W[Celery worker]
    W -->|LangGraph + PostgresSaver checkpoints, tool ledger| PG
    W -->|knowledge + memory| C[(ChromaDB)]
    W -->|Responses API / Messages API, or cassettes in replay mode| LLM[OpenAI / Anthropic]
    W -->|Chat Completions, keys from saved connections| EXT[OpenRouter / Groq / Ollama / ...]
    W -->|OTLP spans| J[Jaeger]
```

* **API** records a run before it queues work, accepts reviewer decisions once per escalation, and is the only
  path the UI uses.
* **Worker** runs one idempotent task, `advance_run(run_id, trigger)`. It reads the checkpoint and either starts
  the graph, resumes an interrupt with `Command(resume=decision)`, continues unfinished work with `invoke(None)`,
  or does nothing. A per-run PostgreSQL advisory lock keeps one executor per run.
* **Tool ledger**: each tool call's side effect and its `tool_executions` row commit in one transaction, keyed by
  `run_id:tool_call_id`. After a crash the resumed step returns the stored result instead of calling the tool.

**Frontend choice: Streamlit.** The whole system is Python, so a Streamlit console reuses the same models and
needs no separate build toolchain. Streamlit's `AppTest` also lets pytest click the real approve and reject chips
headlessly, which the escalation check relies on.

## State machine

```mermaid
stateDiagram-v2
    [*] --> supervisor
    supervisor --> researcher: delegate(researcher)
    supervisor --> operator: delegate(operator)
    supervisor --> finalize: finish(answer)
    supervisor --> supervisor: invalid turn, retry
    supervisor --> human_review: step budget spent, or 2nd invalid turn
    researcher --> tools: valid read-only calls
    researcher --> supervisor: report (no tool call)
    researcher --> researcher: invalid turn, retry
    researcher --> human_review: step budget spent, or 2nd invalid turn
    operator --> human_review: side-effecting calls (approval), budget, or 2nd invalid turn
    operator --> supervisor: report (no tool call)
    operator --> operator: invalid turn, retry
    tools --> researcher: results as untrusted data
    tools --> operator: results as untrusted data
    human_review --> tools: approve (tool_approval)
    human_review --> supervisor: approve (other kinds), back to the active agent
    human_review --> researcher: approve, back to the active agent
    human_review --> operator: approve, back to the active agent
    human_review --> finalize: reject
    finalize --> [*]
```

The typed state schema, each node's responsibility, the edge conditions and the step limits are specified in
[docs/design.md](docs/design.md); the routing functions in `src/athena/graph/routing.py` implement that table.

## Setup

Prerequisites: Docker with Compose v2, and [uv](https://docs.astral.sh/uv/) (it installs Python 3.14 for the
tests if needed). No API keys are needed: the stack replays recorded LLM responses by default.

```bash
docker compose up -d --build --wait
```

Open the console at <http://127.0.0.1:8501>. You are a guest at once: no sign-in, no token. Every port is bound to
127.0.0.1, so only this machine can reach the stack until you publish it yourself.

For scripts and operators, issue API tokens with the CLI (each is printed once). A `reviewer` token is an admin:

```bash
docker compose exec api python -m athena.cli create-token --username alice --role reviewer
```

### Access

| Who | How | Sees and decides | Shared models a day |
| --- | --- | --- | --- |
| Guest | opens the console | own runs, own API keys | 5 (`ATHENA_GUEST_DAILY_RUNS`) |
| Signed in with Google | **Sign in with Google** (once configured, below) | own runs and keys, on any device | 20 (`ATHENA_USER_DAILY_RUNS`) |
| Admin | a verified Google email in `ATHENA_ADMIN_EMAILS`, or a `reviewer` token | every run; shared connections | 20 for Google admins, none for tokens |
| Access token, `requester` | pasted under **Use an access token** in the account menu, or a script | own runs and keys | not limited |

* **Shared models** are the server's built-in providers and connections an admin shared. Runs on them count against
  the daily limit, which resets at 00:00 UTC; over the limit `POST /runs` answers 429 with `Retry-After`. Runs on a
  visitor's own API key never count. On a shared model only an admin can let a run continue past its step budget.
* **Privacy:** people see only their own runs, API keys and long-term memory (a run's agents search only their
  creator's past runs). A run or connection you may not see answers 404. Keys are encrypted and never shown again;
  responses carry only the last four characters, and only to the key's owner.
* **Guests** keep their history as long as the browser tab: a reload starts a new guest. A guest's data (runs,
  audit events, keys, memory, skills and custom agents) is deleted once their session ended more than
  `ATHENA_GUEST_RETENTION_HOURS` (24) ago; the worker checks every hour, or run
  `docker compose exec worker python -m athena.cli purge-guests`.
* **Admins** see everyone's runs (the sidebar switches between Mine and Everyone), decide any run, share
  connections, and are the only ones who can use the presets with a custom URL (Kiro, Ollama, Other), because those
  make the server call addresses on its own network.

#### Configure Google sign-in

1. In Google Cloud Console, create an OAuth client of type **Web application** with the authorized redirect URI
   `http://localhost:8501/oauth2callback`.
2. Put these in `.env` (see `.env.example`):

   ```bash
   ATHENA_GOOGLE_CLIENT_ID=<client id>.apps.googleusercontent.com
   ATHENA_GOOGLE_CLIENT_SECRET=<client secret>
   ATHENA_AUTH_COOKIE_SECRET=<python -c "import secrets; print(secrets.token_urlsafe(48))">
   ATHENA_ADMIN_EMAILS=you@example.com
   ```

   `ATHENA_AUTH_REDIRECT_URI` defaults to `http://localhost:${ATHENA_UI_PORT}/oauth2callback`; set it when the
   console has another public address.
3. `docker compose up -d`. The console shows **Sign in with Google** only when all four console settings are
   present (the cookie secret needs at least 32 characters).

The console exchanges the Google ID token once for an ATHENA session (24 hours, `ATHENA_SESSION_TTL_HOURS`); the
API checks the token's signature against Google's keys, its issuer, audience and expiry. When the session ends
after Google's ID token expired (about an hour after the Google login), the console asks you to sign in with Google
again; Google usually needs one click.

#### Share a free model

Sign in as an admin, open Settings > **API connections**, pick Groq or OpenRouter, paste a free-tier key, press
**Verify**, turn on **Share with everyone as a free model**, and **Save connection**. Everyone now sees its models
(marked "shared") in the model list, within their daily limit; nobody but admins sees the connection itself. On a
public site, share only free-tier keys and leave `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` unset: a guest who reloads
gets a fresh daily allowance (see [docs/threat-model.md](docs/threat-model.md)).

### The console

The console is laid out like ChatGPT: each run is a conversation with the agents.

![The console home](docs/screenshots/home.png)

* **Sidebar:** a highlighted New run button and a **Skills & Agents** entry under it (and, for admins, a Mine /
  Everyone switch), a rounded search field,
  runs waiting for review under an amber NEEDS REVIEW label, history grouped by day under small uppercase labels
  with a colored status icon on each row and the open run highlighted, and an account menu with Settings and Your
  API keys. Guests also find **Sign in with Google** (when configured) and **Use an access token** there; everyone
  else finds Sign out.
* **New run:** guests see a banner that their runs last as long as the tab. Type the task in the raised, rounded
  composer (it shows an indigo focus ring); pick the model, reasoning effort and step budget in the row under it.
  The model picker lists the built-in OpenAI and Anthropic models, the shared connections' models and every model
  of your own verified API connections, each with its company logo and a pill: green **Free** (shared models, which
  count against the daily free runs, OpenRouter `:free` models and local Ollama) or blue **Paid** (billed to your own
  API key). **Auto** at the top uses the most efficient free model; once your daily free runs are used it only
  picks quota-free models (Ollama, OpenRouter `:free`). With more than 8 models a search box filters the list,
  which shows at most 50 rows. The reasoning effort dropdown lists the efforts
  the chosen model accepts and shows **Not available** for models without one. The **Agent** dropdown right beside
  it picks who works on the run: **ATHENA (default)** or one of your saved custom agents, plus a checkbox for every
  skill you installed (an agent's own skills show ticked and greyed out), with shortcuts to **Install skills** and
  **Build an agent**. **Add API** in the same row opens the API
  connections settings. A caption shows how many
  free runs are left today. In replay mode the pill suggestion "EU checkout payment timeouts" starts the one task
  the recordings can answer.
* **A run:** a title bar with the run's status (and a pulsing **Working** marker while it is queued or running), your
  task, then ATHENA's turns (a collapsed list of steps, the specialist's report, and a card with an indigo edge for
  each proposed action with every argument), your decisions, and the final answer. Messages fade in as they
  appear; with the OS setting "reduce motion" nothing animates. When a run needs a decision, its creator (or an
  admin) sees ATHENA ask in the chat (for example "Should I go ahead and create the ticket and send the
  notification?") with suggested answers as chips: go ahead, stop, or **Show me what you saw**. A go-ahead or stop
  asks for confirmation by default, and the chip's text is recorded as the decision comment. The creator can also
  type in the chat instead: that stops the proposed step with the message as the reason, then hands the message to
  ATHENA as a reply once the run has stopped. When a run has
  finished, a **Reply to ATHENA** box lets its creator answer (for example when ATHENA asked a question): the agents
  continue the same conversation with the same model, and earlier actions do not run again. The **Agent map** button in the run's header shows
  a live mind map of the agents: the agent working now glows with its name and current task, and the panel
  estimates when the run will finish (see [docs/ui.md](docs/ui.md#agent-map)). When the agents write code (ask
  ATHENA to build a page, a chart or a small UI), a **Live preview** panel opens beside the chat: HTML, SVG, CSS
  and JavaScript run there in a sandbox with no network access and update as the run goes on, and other
  languages are shown as code and never run (see [docs/ui.md](docs/ui.md#live-preview)).
* **Skills & Agents** (sidebar) has two tabs, and what you save there stays in ATHENA's memory for your account
  (for a guest, for the browser tab's session). **Skills:** install a skill from GitHub by pasting a repository
  (`https://github.com/owner/repo`, its root `SKILL.md`), a folder (`.../tree/<branch>/<path>`), a file
  (`.../blob/<branch>/<path>/SKILL.md`), a `https://raw.githubusercontent.com/...` link or the shorthand
  `owner/repo/path` (`https://` may be left out); or upload a `SKILL.md` (at most 32 KB) or a `.zip` of the skill
  folder. A skill is keyed by its `name`, so installing one with the name of a skill you already have replaces it,
  and the page says so. Each installed skill shows its source,
  a **View** of its instructions and **Remove**. **Agents:** build an agent from scratch with a name, what it is for,
  its role and goal, rules (one per line), an answer style and skills; a live preview shows exactly what ATHENA will
  be told, and **Save to memory** stores it. Saved agents can be edited, deleted, or used with **Use in a new run**,
  which opens the composer with that agent chosen. Skills are instructions only: ATHENA stores the `SKILL.md` text,
  never runs scripts from a skill, and every action with side effects still needs a reviewer. An agent steers the
  supervisor, researcher and operator; it cannot add tools or change the security rules.
* **Settings** (account menu) has four tabs: **API connections** (below); **Preferences** (auto-refresh, relative
  or absolute times, history length, built-in model preselected for new runs, decision confirmation), saved to
  your account; **Account** (who you are, your access and today's free runs); and **System** (the server's
  read-only configuration).

Light and dark themes follow the OS setting; switch in the ⋮ menu. Design notes and more screenshots:
[docs/ui.md](docs/ui.md).

### API connections

Settings → **API connections** (also **Add API** on the home screen) lists the built-in providers and your saved
connections, each with a status badge. Everyone can add their own keys, which only they see and use (admins also
see the shared connections):

1. Pick a provider tile: OpenAI, Anthropic, Kiro, OpenRouter, Groq, Mistral, Together AI, DeepSeek, xAI, Ollama,
   or Other (any OpenAI-compatible Chat Completions server). Each tile fills in the endpoint and links to the page
   where you get a key. Kiro, Ollama and Other take a custom URL, so only admins see them.
2. Paste the API key (and the base URL for Ollama and Other) and press **Verify**. ATHENA calls the provider's
   model list with the key. A green **Connected · N models** badge means the key works; a red badge says why it
   did not, for example a rejected key, a URL that does not answer, or rate limiting.
3. **Save connection** is enabled only after a successful Verify of the same details. The connection's models then
   appear in your home screen's model picker (admins can share it with everyone instead); a saved connection can
   be verified again or removed.

![Verified connection](docs/screenshots/connection-verified.png)

Providers on the Chat Completions API must support function tools, because the agents work through tool calls.
For OpenRouter, ATHENA lists only models whose `supported_parameters` include `tools`. To reach a server on the
Docker host (Ollama, LM Studio, vLLM), use `host.docker.internal` instead of `localhost`.

**Kiro can connect but cannot run tasks.** Kiro has no public model API for tool-calling agents: Kiro API keys
(`ksk_...`) only sign in the Kiro CLI, and the Kiro Crew gateway (`kirocrew gateway`, `http://localhost:5476/v1`,
bearer token from `kirocrew token --bearer`) answers requests that carry function tools with
`422 capability_unavailable`. ATHENA verifies a Kiro Crew gateway and lists its agents, marks the connection
"cannot run ATHENA tasks", leaves it out of the model dropdown, and `POST /runs` refuses it with 422.

Connection models always call the provider, also when `ATHENA_LLM_MODE=replay`; the home screen shows a **Live**
badge for them. Keys are encrypted at rest; see [Assumptions](#assumptions) 18 to 21.
Runs can also be started through the API:

```bash
curl -s -X POST http://127.0.0.1:8000/runs \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"task": "Checkout is failing for EU customers with payment timeouts since 09:00 UTC. Investigate with the runbooks and past incidents, then open a ticket for the owning team and notify the incidents channel."}'
```

In replay mode only that recorded task works; any other task fails with "no recorded interaction matches". To use
the real providers, put `ATHENA_LLM_MODE=live` and `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` in `.env` (see
`.env.example`) and run `docker compose up -d` again.

Sessions: `POST /auth/guest` (no auth; a guest session token, returned once), `POST /auth/google` (body
`{"id_token": ...}`; 503 while Google sign-in is not configured, 401 for an invalid or expired ID token) and
`DELETE /auth/session` (sign out). Other endpoints: `GET /runs` (your runs; admins get everyone's unless they pass
`mine=true`), `GET /runs/{id}` (escalation, tool ledger, audit timeline), `POST /runs/{id}/decision` (the run's
creator or an admin), `POST /runs/{id}/messages` (`{"message": ...}`: the creator replies to a finished run, which
continues the conversation; 409 while it is working or paused; counts like a run on shared models), `GET /me` (who you are, your access and `quota`) and `PUT /me/preferences` (console
preferences), `GET /config` (non-secret server settings), `GET /models` (every model you can run on, each with
`shared`, `tier` (`free` for shared models, OpenRouter `:free` models and Ollama; `paid` for your own key), `company`
(the maker, for the logo), `reasoning_efforts` (empty when the model has none) and `default_effort`, plus `auto.ref`,
the free model Auto picks), `GET /providers` (the provider presets, with `admin_only`) and `GET /connections` (yours; admins also
get the shared ones). Anyone can manage their own connections: `POST /connections/test` (Verify without saving),
`POST /connections` (`"shared": true` needs an admin), `POST /connections/{id}/verify`, `DELETE /connections/{id}`
(409 while active runs use it); custom-URL presets answer 403 for non-admins. A run or connection you may not see
answers 404; a run over the daily limit answers 429 with `Retry-After`.
Skills and custom agents (yours only; another user's answer 404): `GET /skills` (without instructions),
`POST /skills` (`{"content": "<SKILL.md text>"}`, at most 32 KB; 201 new, 200 when a skill of that name was
replaced, and the body's `created` says which; 422 for an
invalid file), `POST /skills/github` (`{"url": ...}`; only GitHub addresses, fetched from
`raw.githubusercontent.com`; 422 for other URLs or no `SKILL.md`, 502 when GitHub cannot be reached),
`GET /skills/{id}` (with instructions), `DELETE /skills/{id}`, `GET /agents`, `POST /agents` (`name`,
`description`, `role`, `rules`, `style`, `skill_ids`; 409 for a duplicate name; 422 when the agent and its skills
are over the 48,000-character run profile cap), `PUT /agents/{id}` and
`DELETE /agents/{id}`.
Responses never include a stored key, only its last four characters. `POST /runs` also accepts `provider`,
`model_ref` (a `ref` from `GET /models`, such as `connection:<id>/<model>`, or `auto` for the most efficient free
model; 422 when there is none; with `auto` an effort the picked model lacks is dropped instead), `reasoning_effort` (one of the model's `reasoning_efforts`; 422 otherwise), `agent_id` (one of
your custom agents) and `skill_ids` (more of your skills, up to 10 with the agent's), which the run keeps as a
snapshot and its summary shows as `agent` and `skills`, and `max_steps` (up to the server's
limit). `POST /runs` and `POST /runs/{id}/messages` take `images`: up to `ATHENA_IMAGE_MAX_PER_MESSAGE` objects
`{"data_b64", "filename", "media_type"}` (PNG, JPEG, WEBP or GIF, decided from the bytes), on a model whose
`GET /models` entry has `"vision": true` (422 `model_does_not_support_images` otherwise). `GET /runs/{id}` lists
their metadata in `attachments`, and `GET /runs/{id}/attachments/{attachment_id}` returns one image to whoever may
see the run. Details: [docs/design.md §9](docs/design.md#9-images). Traces: Jaeger UI at <http://127.0.0.1:16686>, service `athena-worker`, tag `athena.run_id`.

## Running the checks

All checks run with the stack up (`docker compose up -d --build --wait`) and use the recorded LLM responses.

| Check | Command | What it asserts |
| --- | --- | --- |
| Everything | `uv run pytest` | All checks below, the console tests and unit tests (747 tests) |
| Crash-resume | `uv run pytest tests/integration/test_crash_resume.py` | A worker is SIGKILLed after `create_ticket` committed and before the checkpoint; after restart the run resumes from the last checkpoint (new checkpoint's parent is the pre-crash one), each tool has exactly one committed execution, `create_ticket` was served from the ledger, no LLM step ran twice |
| Escalation | `uv run pytest tests/integration/test_escalation.py` | Two runs pause for approval; `docker compose down` + `up`; still paused with the same escalation; open each from the sidebar and approve one and reject the other with the console's buttons (`AppTest`), which call the API; approved run completes with one ticket and one notification, rejected run stops with none; second decision gets 409; auth enforced, and another user's run answers 404 |
| Console | `uv run pytest tests/integration/test_console.py` | Through the Streamlit app (`AppTest`) against the live API: a visitor lands on the home page as a guest, starts the sample run and approves it; bad tokens are refused, a pasted token signs in and sign-out returns to a new guest; the Google buttons appear only with a complete `[auth]` configuration; a task sent from the composer (or the suggestion) starts a run with the chosen provider and step budget, which appears in the sidebar history and pauses for review; users see and decide only their own runs (a link to another's run shows Not found); sidebar search filters the history; preferences save per user and apply on the next sign-in; one-click decisions when confirmation is off; the run page's Agent map shows who is working and the estimated finish, and marks Human review as waiting while a run is paused; Settings shows the server configuration but no secrets; invalid preferences and step budgets get 422 |
| Access | `uv run pytest tests/integration/test_access.py` | Guest sessions with a daily quota; guests and requesters cannot list, open or decide each other's runs, admins see all (`mine=true` for their own); private connections are invisible and unusable to others, shared ones appear as models only; guests get 403 for custom URLs and sharing; the 6th guest run on a shared model gets 429 with `Retry-After` while a run on the guest's own key completes; the signed-in limit of 20; Google sign-in through a local fake JWKS (valid, expired, wrong audience, forged signature, admin and unverified emails); `purge-guests` deletes a gone guest's data and keeps current guests and guests with a running run |
| Provider parity | `uv run pytest tests/unit/test_provider_parity.py` | The same scenario through the OpenAI and Anthropic adapters (real SDKs, vcrpy cassettes) yields the identical normalized tool-call sequence (no stack needed) |
| API connections | `uv run pytest tests/integration/test_connections_api.py` | Against a local fake OpenAI-compatible server: Verify reports a good and a wrong key without saving; a saved connection's models appear in `GET /models` and a run on one completes the full scenario, approval included; a revoked key shows as failed after Verify; names are unique; a Kiro Crew gateway connects but runs on it are refused; internal and metadata URLs are refused; only admins share connections or use custom-URL presets (refused before any call); the console flow (tile, Verify, green badge, Save, dropdown) works through `AppTest` |
| Skills and agents | `uv run pytest tests/integration/test_skills_agents.py` | Upload a `SKILL.md` (201, then 200 when updated), invalid files and non-GitHub URLs get 422; listings omit the instructions; build, edit and delete custom agents (409 for a duplicate name); a run with an agent and skills stores the snapshot, carries them into the prompts after the unchanged first line and pauses for review in replay mode; another user's skills and agents answer 404 and cannot be used; the console flow through `AppTest`: the Skills & Agents page lists a skill, refuses a non-GitHub address, uploads a `SKILL.md`, builds, edits and saves an agent to memory, and a run started from the composer's Agent dropdown carries the agent and skills |
| Images | `uv run pytest tests/integration/test_images_api.py tests/unit/test_images.py` | A task image is stored normalized (PNG/JPEG, EXIF and GPS removed, downscaled) and served to its owner with `nosniff`, `inline` and `private` headers; other guests and users get 404; SVG, HEIC, bad base64, truncated files and a fifth image get 422 with a code and no echoed data, oversized images and bodies 413, and nothing is recorded; models without vision get 422 `model_does_not_support_images`; on a fake vision model the provider receives the task and reply images as `image_url` parts while checkpoints hold no image bytes; the recorded scenario runs with an image on both server providers; deleting a run deletes its images |
| Fresh clone | `git clone <repo> athena && cd athena && docker compose up -d --build --wait && uv run pytest` | The full suite passes from a clean checkout |

Other tests: `tests/integration/test_tracing_and_ledger.py` checks that Jaeger holds a span for every LLM call,
tool call, node and transition of a run, and that two concurrent executions of one tool call produce one side
effect. `tests/unit` covers routing and escalation rules, adapters, schemas, retries, redaction, pins, the access
policy, Google ID token checks (local keys), the console launcher and the guest cleanup rules.

Results of the last fresh-clone run: [docs/verification.md](docs/verification.md).

## Recorded LLM responses

No provider API keys were available while ATHENA was built, so the cassettes in `tests/cassettes/llm` are
**synthesized, not recorded**: `tests/support/synthesize_cassettes.py` runs the real adapters and SDKs against a
mock transport whose responses follow the documented wire formats (OpenAI Responses API objects with encrypted
reasoning items and `function_call` items; Anthropic messages with signed `thinking` blocks and `tool_use` blocks).
The request bodies in the cassettes are exactly what the adapters sent. Real API behavior can still differ in ways
the documentation does not show; re-record before relying on the parity result for a new model.

How replay works: with `ATHENA_LLM_MODE=replay` each provider call runs inside a vcrpy cassette (only the `httpx2`
client the SDKs use is patched). Requests match on conversation structure: agent, user texts, and the name and
arguments of every tool call so far. Tool results are ignored because they hold run-specific values such as
ticket numbers. A worker resumed after a crash therefore gets the next recorded step, however many calls the dead
process made.

Images: the matcher reads only the text parts of a user message, so a run with images replays the recording of
the same text. Before a request is written to a cassette in record mode, every image's base64 data is replaced by
the SHA-256 of its bytes (`athena.providers.replay.scrub_images`), so cassettes never hold attached screenshots.
The synthesized cassettes contain no image requests; recording how a real model answers an image needs live keys.

To record real responses: delete the two cassette files, set the keys, set `ATHENA_LLM_MODE=record`, and run the
scenario (`uv run pytest tests/unit/test_provider_parity.py` in that environment, or a run through the stack).
Real responses will differ from the synthesized ones, so update `tests/support/scenario.py` to match.

## Configuration

All settings are environment variables (`src/athena/config.py`); Compose reads `.env` (git-ignored).

| Variable | Default | Purpose |
| --- | --- | --- |
| `ATHENA_LLM_MODE` | `replay` in Compose, `live` otherwise | `live`, `replay` or `record` |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` | unset | Provider keys (live and record modes) |
| `ATHENA_DEFAULT_PROVIDER` | `openai` | Provider for runs that do not choose one |
| `ATHENA_OPENAI_MODEL`, `ATHENA_ANTHROPIC_MODEL` | `gpt-6.2-sol`, `claude-sonnet-5-6` | Model snapshots |
| `ATHENA_MAX_STEPS` | `12` | LLM calls per approval window |
| `ATHENA_IMAGE_MAX_BYTES` | `5242880` (5 MB) | Largest attached image file |
| `ATHENA_IMAGE_MAX_PER_MESSAGE` | `4` | Images per task or reply (at most 16) |
| `ATHENA_IMAGE_MAX_PIXELS` | `40000000` | Largest width x height, read from the header before decoding (decompression-bomb guard) |
| `ATHENA_IMAGE_MAX_EDGE` | `1568` | Images are stored downscaled to this long edge in pixels |
| `ATHENA_IMAGE_MAX_IN_CONTEXT` | `8` | Newest images of the conversation sent with each LLM call; older ones become a note |
| `POSTGRES_PASSWORD` | local-development value | Database password |
| `ATHENA_TASK_SOFT_TIME_LIMIT_S`, `ATHENA_TASK_TIME_LIMIT_S`, `ATHENA_BROKER_VISIBILITY_TIMEOUT_S` | `900`, `960`, `1200` | Celery soft and hard limits; Redis redelivery delay (must exceed the hard limit) |
| `ATHENA_API_PORT`, `ATHENA_UI_PORT`, `ATHENA_PG_PORT`, `ATHENA_JAEGER_PORT` | `8000`, `8501`, `55432`, `16686` | Host ports on 127.0.0.1 |
| `ATHENA_API_URL` (console) | `http://api:8000` in Compose | Where the console calls the API |
| `ATHENA_PUBLIC_API_URL`, `ATHENA_TRACES_URL` (console) | the host-port URLs | Links shown in Settings, as the browser reaches them |
| `ATHENA_FAULT_HOLD_AFTER_TOOL` | unset | Test hook for the crash check: pause after this tool commits |
| `ATHENA_SECRETS_KEY` | unset: the key in `/var/lib/athena-secrets/fernet.key` | Fernet key that encrypts API keys saved in the console. The `migrate` job creates the key file in the `athenasecrets` volume on first start; set this variable to manage the key yourself (`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`) |
| `ATHENA_CONNECTION_TIMEOUT_S` | `15` | Time limit for Verify requests to a provider |
| `ATHENA_INTERNAL_HOSTS` | the Compose service names | Hosts whose addresses a connection's base URL may not resolve to |
| `ATHENA_GUEST_DAILY_RUNS`, `ATHENA_USER_DAILY_RUNS` | `5`, `20` | Runs a day on shared models for guests and Google users (UTC day; own-key runs are free) |
| `ATHENA_GOOGLE_CLIENT_ID`, `ATHENA_GOOGLE_CLIENT_SECRET` | unset | Google OAuth client (Web application). Unset: no Google sign-in |
| `ATHENA_AUTH_COOKIE_SECRET` (console) | unset | Signs Streamlit's login cookie; 32 characters or more |
| `ATHENA_AUTH_REDIRECT_URI` (console) | `http://localhost:<ATHENA_UI_PORT>/oauth2callback` | Must match the OAuth client's authorized redirect URI |
| `ATHENA_GOOGLE_JWKS_URL` (api) | Google's certs URL | Where the API fetches Google's signing keys |
| `ATHENA_ADMIN_EMAILS` | unset | Comma-separated verified Google emails that are admins |
| `ATHENA_SESSION_TTL_HOURS`, `ATHENA_GUEST_RETENTION_HOURS` | `24`, `24` | Console session lifetime; how long a gone guest's data is kept |

## Assumptions

Decisions made without asking, as instructed:

1. **Agent roles and tasks**: an incident-operations assistant with three agents (supervisor, researcher,
   operator). The supervisor routes with control tools so routing stays a typed, validated decision.
2. **Tools**: `search_knowledge_base` and `search_memory` are read-only. `create_ticket` and `send_notification`
   are side-effecting. Tickets are rows in a local `tickets` table and notifications are rows in a `notifications`
   outbox; no Jira, Slack or email integration exists. A real integration would read the outbox and pass the row's
   `idempotency_key` to the external API.
3. **People and authentication**: visitors are guests (a session per browser tab) or sign in with Google; each
   sees and decides only their own runs. Admins (verified emails in `ATHENA_ADMIN_EMAILS`, and `reviewer` CLI
   tokens) see and decide every run. Every credential is a bearer token stored as a SHA-256 hash: CLI tokens from
   `python -m athena.cli create-token`, and console sessions from `POST /auth/guest` and `POST /auth/google`. The
   console's former automatic `owner` sign-in is retired: the migrate job revokes its token. Runs and tokens from
   before stay as they were; old connections became private to whoever added them (an admin can add and share
   them again).
4. **Deployment target**: local only, Docker Compose, every port bound to 127.0.0.1.
5. **Rejecting stops the run.** The agent does not re-plan after a rejection. Approving a step-limit escalation
   grants another `max_steps` LLM calls.
6. **OpenAI uses the Responses API**, statelessly (`store=false`), replaying output items including encrypted
   reasoning. OpenAI's function-calling guide states that GPT-6 Astra and GPT-6.1 Sol require the Responses API for
   tool calling. Default model `gpt-6.2-sol` at medium effort, per OpenAI's model-selection guide.
7. **Anthropic** uses `claude-sonnet-5-6` with adaptive thinking and `strict` tools; assistant turns are replayed
   unchanged so thinking blocks keep their signatures.
8. **Both providers' strict tool modes** are on, so tool schemas use only the subset both accept (every field
   required, `additionalProperties: false`, no numeric constraints). Pydantic enforces the full constraints.
9. **Cassettes are synthesized** because no API keys were available (see above).
10. **Compose defaults to replay mode** so `docker compose up` followed by `pytest` works without keys.
11. **`POSTGRES_PASSWORD` has a local-development default** in `docker-compose.yml` so a fresh clone starts
    without a `.env`. Set your own value for anything beyond one developer machine. No other secret has a default.
12. **Embeddings** use Chroma's local all-MiniLM-L6-v2 ONNX model, baked into the image at build time.
    `tokenizers` is pinned to 0.23.3 because 1.0.0 removed `Tokenizer.enable_truncation`, which chromadb 1.5.9's
    embedding function calls.
13. **Long-term memory** stores one summary per completed run (task, final answer, executed actions), written by
    the `finalize` node with `id = run_id`. Rejected and failed runs are not remembered.
14. **Crash recovery**: Redis redelivers an unacknowledged task after the visibility timeout (1200 s, larger than
    the 960 s hard time limit). Because that is slow, a starting worker also re-enqueues `queued`/`running` runs whose
    advisory lock is free.
15. **Tracing** goes to Jaeger with in-memory storage, so traces are lost when Jaeger restarts. Spans hold metadata
    only; the normalized text and tool calls of every LLM response are kept in `audit_log`.
16. **Console preferences are stored per user in PostgreSQL** (`user_preferences`), so they follow Google users and
    token users across browsers. Session tokens stay in the server-side Streamlit session only, so a reload starts a
    new guest (Google users are signed in again from Google's cookie, a pasted token must be pasted again).
17. **OWASP review** uses the 2026 edition of the OWASP Top 10 for LLM Applications.
18. **Kiro** is offered as a provider tile, but only as a Kiro Crew gateway connection that verifies and lists
    agents; it cannot run tasks (see [API connections](#api-connections)). Unofficial proxies that reuse a Kiro IDE
    login to reach Kiro's backend were not used.
19. **Other providers** go through one Chat Completions adapter (`providers/chat_completions.py`), since OpenRouter,
    Groq, Mistral, Together AI, DeepSeek, xAI and Ollama all serve that API with function tools. Models are not
    tested for tool-calling quality; a model that does not follow the tool schemas produces invalid turns, and two
    in a row escalate to a reviewer.
20. **Saved API keys** are encrypted with Fernet (`cryptography`) in PostgreSQL. Only the `migrate`, `api` and
    `worker` containers can read the encryption key; the console never sees a stored key. A connection belongs to
    the person who added it; only admins can share one with everyone or use a preset with a custom URL.
21. **Connection models call the provider even in replay mode**, since nothing was recorded for them. Base URLs
    must be http or https and may not point at loopback, link-local or ATHENA's own services; redirects are not
    followed, and provider error bodies are never shown.

## Dependency pins and API verification

Versions were checked against PyPI and Docker Hub on 2026-12-23 and are the latest releases except where noted.
`uv.lock` pins every transitive package with hashes; `tests/unit/test_pins.py` fails if a pin is loosened.

| Package | Version | Package | Version |
| --- | --- | --- | --- |
| langgraph | 1.3.6 | langgraph-checkpoint | 4.4.2 |
| langgraph-checkpoint-postgres | 3.3.0 | openai | 3.76.1 |
| anthropic | 2.25.0 | httpx2 | 2.18.1 |
| celery[redis] / kombu | 5.7.0 / 5.7.0 | redis (client) | 8.2.1 |
| chromadb-client | 1.5.9 | onnxruntime | 1.32.0 |
| tokenizers | 0.23.3 (1.0.0 is incompatible) | psycopg[binary] / psycopg-pool | 3.3.10 / 3.3.4 |
| pydantic / pydantic-settings | 2.14.4 / 2.16.4 | tenacity | 9.2.1 |
| fastapi / uvicorn | 0.168.4 / 0.58.0 | streamlit | 1.69.0 |
| vcrpy | 10.0.0 | opentelemetry-api / sdk / exporter-otlp-proto-http | 1.46.2 |
| pytest / pytest-timeout | 9.2.0 / 2.4.0 | cryptography | 51.0.1 |
| authlib (Streamlit's `st.login`) | 1.10.0 | joserfc (Google ID token checks) | 1.8.0 |

Images (tag and digest in `docker-compose.yml` and `Dockerfile`): `postgres:18.7-alpine3.25`,
`redis:8.12.2-alpine`, `chromadb/chroma:1.5.9`, `jaegertracing/jaeger:2.23.0`, `python:3.14.11-slim-trixie`,
`ghcr.io/astral-sh/uv:0.11.7`.

API facts confirmed in the installed versions before use (source introspection and the providers' current docs):

* LangGraph 1.3.6: `interrupt(value, response_schema=...)` validates the resume value; `invoke(..., durability="sync")`;
  `invoke(None, config)` resumes unfinished work; `StateSnapshot.interrupts`; `PostgresSaver` needs
  `autocommit=True`, `prepare_threshold=0`, `dict_row` connections and a one-time `setup()`.
* OpenAI SDK 3.x and Anthropic SDK 2.x use `httpx2` (not `httpx`); vcrpy supports `httpx2` since 8.2.0 and has
  `skip_patchers` in 10.0.0.
* Celery 5.7: `task_acks_late`, `task_reject_on_worker_lost`, new `task_retry_on_worker_lost` (bounded re-send when
  a pool child dies), `worker_soft_shutdown_timeout`, Redis `visibility_timeout` in `broker_transport_options`.
* Chroma 1.5.9 `HttpClient` has no request timeout, so ATHENA applies its own.
* Jaeger 2.23 serves its query API at `/api/v3/traces` (OTLP JSON); the v1 `/api/traces` path returns 404.

## Repository layout

```
src/athena/
  graph/        state schema, prompts, routing (conditional edges), nodes, builder
  providers/    LLMProvider interface, OpenAI, Anthropic and Chat Completions adapters, model refs, vcrpy replay,
                retries + spans
  connections/  API connections: provider presets, URL guard, Verify probe, encrypted key store
  tools/        Pydantic tool schemas, untrusted-data envelope, idempotent executor (ledger)
  runner.py     advance_run logic (idempotent, lock-protected)
  worker.py     Celery app, tasks (advance_run, hourly purge_guests), recovery scan
  api.py        FastAPI
  auth/         identities and access policy, Google ID token verification
  cleanup.py    guest data cleanup
  ui/           Streamlit console (chat layout): app.py, views/home.py + views/run.py, chat.py, connections_ui.py,
                sign_in.py, launch.py (writes Google [auth] secrets), mindmap.py + mindmap_ui.py (agent map),
                theme in .streamlit/
  db.py, repository.py, memory.py, tracing.py, logging_setup.py, config.py, cli.py
knowledge/      runbooks seeded into ChromaDB
tests/unit/     no Docker needed
tests/integration/  needs the Compose stack
tests/cassettes/llm/  recorded (synthesized) provider responses
docs/           design, threat review, verification output
```
