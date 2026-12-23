# ATHENA

ATHENA is a multi-agent orchestration system for incident operations. A supervisor agent delegates research to a
read-only researcher and actions to an operator; every action that changes something outside the run waits for a
human reviewer. Runs are LangGraph state machines checkpointed in PostgreSQL, executed by Celery workers, and they
survive worker crashes and full restarts without repeating side effects.

Stack: Python 3.14, LangGraph 1.3 (`StateGraph`, `interrupt()`, `Command(resume=...)`, `PostgresSaver`), OpenAI
Responses API and Anthropic Messages API behind one provider interface, PostgreSQL 18, ChromaDB 1.5, Redis 8 and
Celery 5.7, FastAPI, Streamlit, OpenTelemetry with Jaeger.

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
needs no separate build toolchain. Streamlit's `AppTest` also lets pytest click the real Approve and Reject buttons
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
docker compose exec api python -m athena.cli create-token --username alice --role reviewer
```

The second command prints a token once. Open the console at <http://127.0.0.1:8501> and paste it.

### The console

The console is laid out like ChatGPT: each run is a conversation with the agents.

![The console home](docs/screenshots/home.png)

* **Sidebar:** New run, search, runs waiting for review, history grouped by day, and an account menu with Settings
  and Sign out.
* **New run:** type the task in the composer; pick the provider and step budget under it. In replay mode the
  suggestion "EU checkout payment timeouts" starts the one task the recordings can answer.
* **A run:** your task, then ATHENA's turns (a collapsed list of steps, the specialist's report, and a card for
  each proposed action with every argument), your decisions, and the final answer. When a run needs a decision, a
  review bar offers Approve and Reject, with a confirmation step by default.
* **Settings** (account menu): auto-refresh, relative or absolute times, history length, provider for new runs,
  decision confirmation; your account and role; and the server's read-only configuration. Preferences are saved
  to your account.

Light and dark themes follow the OS setting; switch in the ⋮ menu. Design notes and more screenshots:
[docs/ui.md](docs/ui.md).
Runs can also be started through the API:

```bash
curl -s -X POST http://127.0.0.1:8000/runs \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"task": "Checkout is failing for EU customers with payment timeouts since 09:00 UTC. Investigate with the runbooks and past incidents, then open a ticket for the owning team and notify the incidents channel."}'
```

In replay mode only that recorded task works; any other task fails with "no recorded interaction matches". To use
the real providers, put `ATHENA_LLM_MODE=live` and `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` in `.env` (see
`.env.example`) and run `docker compose up -d` again.

Other endpoints: `GET /runs`, `GET /runs/{id}` (escalation, tool ledger, audit timeline), `POST /runs/{id}/decision`
(`reviewer` role), `GET /me` and `PUT /me/preferences` (console preferences), `GET /config` (non-secret server
settings). `POST /runs` also accepts `provider` and `max_steps` (up to the server's limit). Traces: Jaeger UI at
<http://127.0.0.1:16686>, service `athena-worker`, tag `athena.run_id`.

## Running the checks

All checks run with the stack up (`docker compose up -d --build --wait`) and use the recorded LLM responses.

| Check | Command | What it asserts |
| --- | --- | --- |
| Everything | `uv run pytest` | All checks below, the console tests and unit tests (110 tests) |
| Crash-resume | `uv run pytest tests/integration/test_crash_resume.py` | A worker is SIGKILLed after `create_ticket` committed and before the checkpoint; after restart the run resumes from the last checkpoint (new checkpoint's parent is the pre-crash one), each tool has exactly one committed execution, `create_ticket` was served from the ledger, no LLM step ran twice |
| Escalation | `uv run pytest tests/integration/test_escalation.py` | Two runs pause for approval; `docker compose down` + `up`; still paused with the same escalation; open each from the sidebar and approve one and reject the other with the console's buttons (`AppTest`), which call the API; approved run completes with one ticket and one notification, rejected run stops with none; second decision gets 409; auth and roles enforced |
| Console | `uv run pytest tests/integration/test_console.py` | Through the Streamlit app (`AppTest`) against the live API: bad tokens are refused and sign-out works; a task sent from the composer (or the suggestion) starts a run with the chosen provider and step budget, which appears in the sidebar history and pauses for review; requesters see the review but no Approve / Reject; sidebar search filters the history; preferences save per user and apply on the next sign-in; one-click decisions when confirmation is off; Settings shows the server configuration but no secrets; invalid preferences and step budgets get 422 |
| Provider parity | `uv run pytest tests/unit/test_provider_parity.py` | The same scenario through the OpenAI and Anthropic adapters (real SDKs, vcrpy cassettes) yields the identical normalized tool-call sequence (no stack needed) |
| Fresh clone | `git clone <repo> athena && cd athena && docker compose up -d --build --wait && uv run pytest` | The full suite passes from a clean checkout |

Other tests: `tests/integration/test_tracing_and_ledger.py` checks that Jaeger holds a span for every LLM call,
tool call, node and transition of a run, and that two concurrent executions of one tool call produce one side
effect. `tests/unit` covers routing and escalation rules, adapters, schemas, retries, redaction and pins.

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
| `POSTGRES_PASSWORD` | local-development value | Database password |
| `ATHENA_TASK_SOFT_TIME_LIMIT_S`, `ATHENA_TASK_TIME_LIMIT_S`, `ATHENA_BROKER_VISIBILITY_TIMEOUT_S` | `900`, `960`, `1200` | Celery soft and hard limits; Redis redelivery delay (must exceed the hard limit) |
| `ATHENA_API_PORT`, `ATHENA_UI_PORT`, `ATHENA_PG_PORT`, `ATHENA_JAEGER_PORT` | `8000`, `8501`, `55432`, `16686` | Host ports on 127.0.0.1 |
| `ATHENA_API_URL` (console) | `http://api:8000` in Compose | Where the console calls the API |
| `ATHENA_PUBLIC_API_URL`, `ATHENA_TRACES_URL` (console) | the host-port URLs | Links shown in Settings, as the browser reaches them |
| `ATHENA_FAULT_HOLD_AFTER_TOOL` | unset | Test hook for the crash check: pause after this tool commits |

## Assumptions

Decisions made without asking, as instructed:

1. **Agent roles and tasks**: an incident-operations assistant with three agents (supervisor, researcher,
   operator). The supervisor routes with control tools so routing stays a typed, validated decision.
2. **Tools**: `search_knowledge_base` and `search_memory` are read-only. `create_ticket` and `send_notification`
   are side-effecting. Tickets are rows in a local `tickets` table and notifications are rows in a `notifications`
   outbox; no Jira, Slack or email integration exists. A real integration would read the outbox and pass the row's
   `idempotency_key` to the external API.
3. **Reviewers and authentication**: users with the `reviewer` role decide escalations; `requester` users can
   start and view runs. Authentication is a per-user bearer token issued by `python -m athena.cli create-token`,
   stored as a SHA-256 hash. No SSO.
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
16. **Console preferences are stored per user in PostgreSQL** (`user_preferences`), so they follow the user across
    browsers. The token itself stays in the server-side Streamlit session only, so a reload asks for it again.
17. **OWASP review** uses the 2026 edition of the OWASP Top 10 for LLM Applications.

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
| pytest / pytest-timeout | 9.2.0 / 2.4.0 | | |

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
  providers/    LLMProvider interface, OpenAI and Anthropic adapters, vcrpy replay, retries + spans
  tools/        Pydantic tool schemas, untrusted-data envelope, idempotent executor (ledger)
  runner.py     advance_run logic (idempotent, lock-protected)
  worker.py     Celery app, task, recovery scan
  api.py        FastAPI
  ui/           Streamlit console (chat layout): app.py, views/home.py + views/run.py, chat.py, theme in .streamlit/
  db.py, repository.py, memory.py, tracing.py, logging_setup.py, config.py, cli.py
knowledge/      runbooks seeded into ChromaDB
tests/unit/     no Docker needed
tests/integration/  needs the Compose stack
tests/cassettes/llm/  recorded (synthesized) provider responses
docs/           design, threat review, verification output
```
