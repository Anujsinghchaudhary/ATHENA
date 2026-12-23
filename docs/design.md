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
| PostgreSQL `tickets`, `notifications`, `api_tokens` | Side-effect targets and reviewer credentials (SHA-256 hashes) | Tool execution; CLI |
| ChromaDB `athena_knowledge` | Runbooks from `knowledge/*.md` | Worker start (upsert by file name, so restarts do not duplicate) |
| ChromaDB `athena_memory` | One document per completed run: task, final answer, tools executed | `finalize` node, upsert with `id = run_id`, so a replayed `finalize` cannot duplicate it |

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
