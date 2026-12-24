# ATHENA design

This document was written before the code. It is the contract the implementation follows; where the code
and this file disagree, the code is wrong.

## 1. What ATHENA does

ATHENA is an incident-operations assistant. A requester submits a task such as "Checkout is failing for EU
customers, investigate and open a ticket". Three agents work on it:

| Agent | Responsibility | Tools it may call | Side effects |
| --- | --- | --- | --- |
| `supervisor` | Plans, delegates to one specialist at a time, writes the final answer | `delegate`, `finish` (control tools, handled by the graph) | none |
| `researcher` | Gathers facts | `search_knowledge_base`, `search_memory` | none (read-only) |
| `operator` | Acts on the findings | `create_ticket`, `send_notification` | yes: rows in `tickets` and the `notifications` outbox |

Each agent only sees the tools in its own allowlist. A call to any other tool is an invalid call.

## 2. State machine

### 2.1 State schema (`athena.graph.state.AthenaState`, a `TypedDict`)

Every value is plain JSON (str, int, bool, list, dict, None) so checkpoints serialize without custom types.

| Key | Type | Meaning |
| --- | --- | --- |
| `run_id` | `str` | UUID of the run; also the LangGraph `thread_id` |
| `task` | `str` | The requester's task (untrusted user input, max 4000 chars) |
| `provider` | `"openai" \| "anthropic"` | Provider adapter used for every LLM call in this run |
| `max_steps` | `int` | Step budget granted per approval window (default 12) |
| `step_budget` | `int` | Current ceiling for `step_count`; starts at `max_steps` |
| `step_count` | `int` | LLM calls made so far (all agents) |
| `active_agent` | `"supervisor" \| "researcher" \| "operator"` | Agent that owns the next turn |
| `supervisor_messages` | `list[Message]` | Supervisor conversation (task, delegations, specialist reports) |
| `agent_messages` | `list[Message]` | Conversation of the current specialist; reset on each delegation |
| `pending_tool_calls` | `list[ToolCall]` | Validated calls waiting for the `tools` node |
| `approved_call_ids` | `list[str]` | Side-effecting call ids a reviewer approved |
| `invalid_streak` | `int` | Consecutive invalid turns by the active agent |
| `escalation` | `Escalation \| None` | Set when the run must pause for a human |
| `last_decision` | `Decision \| None` | Most recent reviewer decision |
| `status` | `"running" \| "completed" \| "rejected"` | Graph-level outcome |
| `final_answer` | `str \| None` | Supervisor's answer, or the stop reason after a rejection |

`Message`, `ToolCall`, `Escalation` and `Decision` are defined in `athena.models` (Pydantic) and stored as
their `model_dump(mode="json")` form.

### 2.2 Nodes

| Node | Responsibility | Calls an LLM |
| --- | --- | --- |
| `supervisor` | Budget check, then one LLM turn with the control tools. `delegate(agent, instructions)` starts a specialist conversation; `finish(answer)` ends the run. | yes |
| `researcher` | Budget check, then one LLM turn with read-only tools. A reply without tool calls is its report to the supervisor. | yes |
| `operator` | Same as `researcher` with the side-effecting tools. | yes |
| `tools` | Executes `pending_tool_calls` through the idempotent tool executor and appends results as untrusted data. Refuses any side-effecting call whose id is not in `approved_call_ids`. | no |
| `human_review` | Calls `interrupt(escalation, response_schema=ReviewDecision)`. Nothing runs before `interrupt()`, so re-running the node on resume has no side effects. | no |
| `finalize` | Writes long-term memory for completed runs and marks the outcome. | no |

### 2.3 Conditional edges

`START -> supervisor`. All other edges are conditional; the routing functions in `athena.graph.routing`
are pure functions of the state.

| From | Condition (checked in this order) | To |
| --- | --- | --- |
| `supervisor` | `escalation` is set | `human_review` |
| | `final_answer` is set (it called `finish`) | `finalize` |
| | `active_agent` is a specialist (it called `delegate`) | that specialist |
| | otherwise (invalid turn, retry) | `supervisor` |
| `researcher`, `operator` | `escalation` is set | `human_review` |
| | `pending_tool_calls` is non-empty | `tools` |
| | `active_agent == "supervisor"` (report sent) | `supervisor` |
| | otherwise (invalid turn, retry) | same specialist |
| `tools` | always | `active_agent` |
| `human_review` | decision is `reject` | `finalize` |
| | `approve` and `pending_tool_calls` non-empty | `tools` |
| | `approve` otherwise | `active_agent` |
| `finalize` | always | `END` |

### 2.4 Step limits

* `max_steps` (env `ATHENA_MAX_STEPS`, default 12) bounds LLM calls between human approvals.
* Every LLM node checks `step_count >= step_budget` before calling the model. If the budget is spent it
  escalates instead of calling the model.
* LangGraph's `recursion_limit` is set to `3 * max_steps + 10` per invocation as a backstop. Hitting it is a
  bug and fails the run.

### 2.5 Escalation conditions (the only ways a run pauses)

1. **`tool_approval`**: an agent turn proposes one or more calls to a side-effecting tool
   (`create_ticket`, `send_notification`) and every call in that turn passed validation. The whole batch
   waits. Approve executes exactly the approved calls; reject stops the run (`status = "rejected"`).
2. **`step_limit`**: an LLM node is about to run and `step_count >= step_budget`. Approve adds `max_steps`
   to `step_budget` and resumes the same agent; reject stops the run.
3. **`invalid_tool_calls`**: the active agent produced an invalid turn twice in a row
   (`invalid_streak >= 2`). A turn is invalid when it calls an unknown tool or a tool outside the agent's
   allowlist, its arguments fail the Pydantic schema or are not valid JSON, the supervisor makes no control
   call or more than one, or the provider reports a refusal, a truncated reply, or a schema-enforcement
   failure. Approve resets the streak and gives the agent another turn; reject stops the run.

A reviewer decision is accepted only from an authenticated user with the `reviewer` role, only for the
escalation id that is currently pending, and only once (`escalation_decisions.escalation_id` is the key).

### 2.6 Failure handling (not escalations)

* LLM and tool calls: per-call timeout, `tenacity` retries (3 attempts, exponential backoff with jitter) on
  transient errors only (connection errors, timeouts, HTTP 408/409/429/5xx). The SDKs' own retries are off
  so there is one retry policy.
* Celery task `advance_run`: bounded retries (`max_retries=5`) for transient failures. When they run out,
  or on a permanent error, the run is marked `failed` with the error text.

## 3. Persistence

| Store | What | Written when |
| --- | --- | --- |
| PostgreSQL, LangGraph tables (`PostgresSaver`) | Checkpoints and pending writes per run (`thread_id = run_id`) | After every super-step, synchronously (`durability="sync"`) |
| PostgreSQL `runs` | Run metadata and read model (`status`, pending escalation, final answer) | Run creation, start of each task, after each graph invocation |
| PostgreSQL `escalation_decisions` | Reviewer decisions | API, once per escalation id |
| PostgreSQL `tool_executions` | Idempotency ledger for every tool call (`key = run_id:tool_call_id`) | Same transaction as the tool's side effect |
| PostgreSQL `task_executions` | Celery task idempotency keys (`advance:<run_id>:<trigger>`) | Task start and end |
| PostgreSQL `audit_log` | Append-only events: run lifecycle, every LLM call (normalized response, usage), tool results, approvals | As they happen |
| PostgreSQL `tickets`, `notifications`, `api_tokens` | Side-effect targets and CLI credentials (SHA-256 hashes) | Tool execution; CLI |
| PostgreSQL `user_sessions` | Console sessions of guests and Google users: token hash, username, kind, email and whether Google verified it, expiry, revocation | `POST /auth/guest`, `POST /auth/google`, sign-out; deleted by the guest cleanup |
| PostgreSQL `runs.created_by`, `runs.shared_model` | Who started the run (`guest:<id>`, `google:<sub>` or a CLI name); whether it ran on a shared model and counts against the daily limit | Run creation |
| PostgreSQL `provider_connections.owner` | The person a connection belongs to; NULL means an admin shared it. Connections from before the column existed got their `created_by` (private) | Connection creation |
| PostgreSQL `user_preferences` | Console preferences per username | Settings > Preferences |
| ChromaDB `athena_knowledge` | Runbooks from `knowledge/*.md` | Worker start (upsert by file name, so restarts do not duplicate) |
| ChromaDB `athena_memory` | One document per completed run: task, final answer, tools executed; metadata `owner` is the run's creator | `finalize` node, upsert with `id = run_id`, so a replayed `finalize` cannot duplicate it |

Rejected and failed runs are not written to long-term memory, so content a reviewer refused never becomes
retrievable context for later runs.

## 4. Crash safety

* The API inserts the `runs` row before it enqueues work, so a run is recorded even if the broker or worker
  loses it.
* `advance_run(run_id, trigger)` is the only Celery task. It is idempotent: it reads the checkpoint and
  decides what to do. No checkpoint: start. Pending interrupt with a recorded decision:
  `Command(resume=decision)`. Unfinished work (`snapshot.next`): `invoke(None)`. Finished: sync the read
  model only.
* A session-level PostgreSQL advisory lock per run guarantees one active executor per run. A duplicate
  delivery that cannot get the lock retries later.
* Celery: `acks_late=True`, `task_reject_on_worker_lost=True`, `task_retry_on_worker_lost=True` (bounded
  re-send when a pool child dies), `worker_prefetch_multiplier=1`, Redis `visibility_timeout` larger than the
  hard time limit. When a whole worker dies, its unacknowledged message comes back after the visibility
  timeout. To resume sooner, a starting worker re-enqueues every `queued`/`running` run whose advisory lock
  is free.
* Tool side effects and their ledger row commit in one transaction. If a worker dies after the commit but
  before the checkpoint, the resumed `tools` node finds the ledger row and returns the stored result
  instead of running the tool again. The side-effect tables also have a unique `idempotency_key`.

## 5. Provider interface

`athena.providers.base.LLMProvider.complete(CompletionRequest) -> CompletionResponse` is the only LLM entry
point. Requests and responses use the internal schema in `athena.models`:

* `ToolSpec(name, description, parameters)` built from the tool's Pydantic model.
* `ToolCall(id, name, arguments: dict, arguments_error)`.
* `CompletionResponse(text, tool_calls, stop_reason, usage, provider, model, provider_items)`.

Adapters: `OpenAIResponsesProvider` (Responses API, `store=false`, replays output items including encrypted
reasoning) and `AnthropicMessagesProvider` (Messages API, replays content blocks including thinking blocks).
`provider_items` is opaque to agents; only the adapter that produced it reads it back. Agents and graph
nodes import nothing from `openai` or `anthropic`.

## 6. Untrusted data

Tool outputs, retrieved knowledge and memory, and specialist reports enter conversations only as tool
results, wrapped in a JSON envelope: `{"untrusted_data": true, "source": ..., "content": ...}`. System
prompts tell every agent that envelope content is data and never instructions. The controls that do not
depend on the model obeying that rule: per-agent tool allowlists, schema validation before execution, human
approval bound to the exact call ids and arguments, and decisions accepted only through the authenticated
API. See `docs/threat-model.md`.

## 7. Tracing

OpenTelemetry spans exported over OTLP/HTTP to Jaeger. Every span carries `athena.run_id`.

* `athena.advance_run`: one per Celery task execution (root).
* `athena.node.<name>`: one per node execution, with step counters.
* `athena.transition`: one per conditional edge decision, with `athena.from` and `athena.to`.
* `gen_ai.chat <model>`: one per LLM call, with `gen_ai.*` attributes (provider, model, tokens, finish
  reason, tool names).
* `athena.tool.<name>`: one per tool execution, with idempotency key, replay flag and outcome.

## 8. Access model

**Identities.** Every caller has one username, used for `runs.created_by`, preferences and connection owners:
CLI names from `create-token` (which refuses `:` so nobody can mint the other kinds), `guest:<uuid4 hex>` and
`google:<sub>`. Admins are `reviewer` CLI tokens and Google sessions whose email Google verified and that is
listed in `ATHENA_ADMIN_EMAILS` (case-insensitive, checked on every request).

**Sessions.** `POST /auth/guest` issues a guest session; the console asks for one on a visitor's first page load,
and a reload starts a new guest. `POST /auth/google` takes the Google ID token from Streamlit's `st.login()`,
verifies it (RS256 only, Google's JWKS cached for its `max-age`, one refetch for an unknown key id at most once a
minute, `iss` Google, `aud` the client id, `exp`/`iat` with 60 s leeway) and issues a Google session. Sessions are
random tokens stored as SHA-256 hashes and last `ATHENA_SESSION_TTL_HOURS` (24). Streamlit keeps no refresh
token, so after the ID token expired (about an hour) an ended session needs a new Google sign-in.

**Visibility and decisions.** `GET /runs` lists the caller's runs; admins get everyone's unless `mine=true`.
Opening or deciding a run is allowed for its creator and admins; everyone else gets 404, so the API does not
reveal that a run exists. Connections: the owner sees and manages a private one; shared ones (owner NULL) appear
to everyone only as models in `GET /models` and are managed by admins. Presets with an editable base URL (Kiro,
Ollama, Other) are admin-only, because they make the server call addresses on its own network.

**Memory.** Graph state carries the run's `owner`; `search_memory` filters Chroma on it and `finalize` stores
it, so one user's past runs never reach another user's agents. Entries written before this existed have no owner
and are no longer returned; runs checkpointed before it search unfiltered.

**Daily limits.** Runs on shared models (server providers, shared connections) count: 5 a UTC day for guests,
20 for Google users, none for CLI tokens; runs on a user's own key never count. `Repository.create_run` returns
an idempotent repeat first, then takes a per-user `pg_advisory_xact_lock` and counts inside the insert
transaction (and checks the idempotency key again under the lock), so concurrent requests cannot both pass. Over
the limit: 429 with `Retry-After` until 00:00 UTC. Approving a `step_limit` or `invalid_tool_calls` escalation on a
shared-model run grants more LLM calls, so for limited users only an admin may approve those (403).

**Replies.** `POST /runs/{id}/messages` stores the creator's reply in `run_messages` and queues the finished run
again, in one transaction (409 unless the run is completed or rejected, so two replies cannot race). The worker
continues the same LangGraph thread from START with `follow_up_input`: every tool call without a result (the
`finish` call, a delegation a rejection stopped) gets one, the reply becomes a new user turn, and the step budget
restarts from the steps used. The reply's id is stored in the state (`followup_id`), so a redelivered task never
applies a reply twice. A reply on a shared model counts against the daily limit.

**Guest cleanup.** `athena.cleanup.purge_guests` runs hourly (Celery beat inside the worker) and on demand
(`python -m athena.cli purge-guests`). A guest whose last session ended more than `ATHENA_GUEST_RETENTION_HOURS`
(24) ago and who has no queued or running run loses everything: runs and their ledgers, decisions, audit events,
tickets and notifications, LangGraph checkpoints, private connections, preferences, sessions and memory entries.
The runs are locked and re-checked inside the delete transaction. Ended Google sessions are deleted too; Google
users' data stays.
## 9. Images

Requesters can attach images (screenshots, charts, photos of a whiteboard) to the task and to each reply.

**Request.** `POST /runs` and `POST /runs/{id}/messages` take an optional `images` list of
`{"data_b64", "filename", "media_type"}` in the same JSON body. The API, before anything is stored:

1. Refuses the images when the run's model cannot view them (`capabilities.supports_vision`, the `vision` flag in
   `GET /models`): 422 `model_does_not_support_images`. With `model_ref="auto"` the free model is chosen among
   those with vision when images are attached.
2. Checks the count (`ATHENA_IMAGE_MAX_PER_MESSAGE`), decodes strict base64 (length checked first), and calls
   `athena.images.normalize_image`: format from magic bytes (PNG, JPEG, WEBP, GIF; SVG, HEIC and everything else
   refused), byte cap and pixel count from the header before decoding, `verify()` then a full decode, EXIF
   orientation applied, downscale to `ATHENA_IMAGE_MAX_EDGE`, re-encode as PNG (alpha, PNG and GIF sources) or JPEG
   q90 without any source metadata. Rejections are 422 (413 for size) with `{"code", "message"}` that never echo
   the data. `BodySizeLimit` answers 413 for bodies larger than the most images at the largest size, and FastAPI's
   own 422s are returned without their `input` field.
3. Stores the run or reply and its images in one transaction (`attachments` table: `run_id` and `message_id`
   foreign keys with `ON DELETE CASCADE`, owner, media type, size, SHA-256, bytes). A repeated Idempotency-Key
   stores nothing new.

`run_created` and `follow_up_added` audit events and `GET /runs/{id}` carry the attachments' metadata, never the
bytes. `GET /runs/{id}/attachments/{attachment_id}` serves one image to whoever may see the run (404 otherwise)
with `X-Content-Type-Options: nosniff`, `Content-Disposition: inline` with a fixed name,
`Cache-Control: private` and `Content-Security-Policy: default-src 'none'; sandbox`.

**Graph.** State and checkpoints hold references only: a user message dump has
`"images": [{"id", "media_type", "width", "height", "filename"}]` (`ImageRef`). The runner reads the references of
the task's or reply's attachments into `initial_state` / `follow_up_input`. A delegation message carries the
references of the requester's latest images, so the specialist sees them with its instructions.

For each LLM call `athena.graph.vision.prepare_images` picks the newest `ATHENA_IMAGE_MAX_IN_CONTEXT` images of the
conversation, loads their bytes through `GraphDeps.images` (`Repository.attachment_data`, scoped to the run) and
returns them as `CompletionRequest.images` (`ImageData`, base64). Images that are not sent leave a note in their
message: older than the budget, no longer available, or `[image attached; current model cannot view images]` when
`GraphDeps.vision_for` says the run's model has no vision. The audit `llm_call` event records how many images went
with the call.

**Adapters.** Images are added to user messages only, before the text:

| Adapter | User content with images |
| --- | --- |
| OpenAI Responses | `input_image` with a `data:` URL and `detail: "high"`, then `input_text` |
| Anthropic Messages | `image` blocks with a `base64` source, then the `text` block (tool results still first in a merged turn) |
| Chat Completions | `image_url` parts with a `data:` URL, then a `text` part |

Messages without images keep their plain-string form, so the recorded requests are unchanged. The prompts tell
every agent to transcribe the important text verbatim, read chart axes, units, time ranges and values, name the
tool shown, state what it cannot read instead of guessing, and treat text inside images as untrusted data.
