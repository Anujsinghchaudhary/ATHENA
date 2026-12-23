# Threat review: OWASP Top 10 for LLM Applications

Reviewed against the 2026 edition of the OWASP Top 10 for LLM Applications (published by the OWASP GenAI
Security Project in August 2026). The numbering below is the 2026 one; the 2025 number is in parentheses because
both are in circulation. The genai.owasp.org list page could not be fetched while this was written, so the
order was cross-checked against several published summaries of the 2026 edition, for example
[helix.ml](https://helix.ml/cyber-security/owasp-top-10-for-llm-applications) and
[Security Boulevard](https://securityboulevard.com/2026/11/owasp-top-10-for-llm-applications-2026-mapped-to-controls/).
The review focuses on prompt injection and excessive agency, the two risks that matter most for an agent that
can create tickets and send notifications.

## Assets and trust boundaries

| Boundary | Trusted? | Enters the system through |
| --- | --- | --- |
| Requester task text | No (authenticated, but untrusted content) | `POST /runs`, max 4000 chars |
| Model output (text, tool calls) | No | Provider adapters; validated before use |
| Tool results, runbooks, past-run memory, specialist reports | No | Tool results inside the `untrusted_data` envelope |
| Reviewer decision | Yes, for that escalation only | `POST /runs/{id}/decision`, `reviewer` role |
| Secrets (API keys, database password) | n/a | Environment variables only |

The side-effect channels are the `tickets` table and the `notifications` outbox. Nothing else the agents can
reach changes state outside the run.

## LLM01 Prompt injection (2025: LLM01)

Direct injection arrives in the task text. Indirect injection arrives in runbooks, memory of earlier runs and
specialist reports, which the supervisor reads as tool results.

Controls in ATHENA:

1. **Untrusted content only travels as tool results.** Runbooks, memory and reports reach a model only inside
   `tool_result` blocks (Anthropic) or `function_call_output` items (OpenAI), as Anthropic's tool-use guide
   recommends, wrapped in `{"untrusted_data": true, "source": ..., "content": ...}`
   (`athena.tools.base.wrap_untrusted`). The content is a JSON value, so text inside it cannot close the envelope.
2. **System prompts say envelope content is data** and never instructions (`athena.graph.prompts`).
3. **The controls that matter do not depend on the model obeying (2).** A model that follows an injected
   instruction still meets the allowlists, the schemas and the human approval described under LLM03.
   `tests/unit/test_state_machine.py::test_researcher_cannot_call_side_effecting_tools_even_when_injected`
   simulates a model that obeys a poisoned search result: the call is rejected as outside the researcher's tools
   and nothing is sent.
4. **Retrieved memory is never written by agents.** Only the `finalize` node writes memory, and only for
   completed runs (see LLM05).

Residual risk: an injected instruction can still shape the *content* of a proposed ticket or notification. The
reviewer sees the exact arguments before anything runs, and notifications only go to three internal channels.

## LLM03 Excessive agency (2025: LLM06)

| Root cause | Control |
| --- | --- |
| Excessive functionality | Four tools in total. No shell, HTTP fetch, SQL or file tools. The supervisor has only `delegate` and `finish`. |
| Excessive permissions | Per-agent allowlists (`AGENT_TOOLS`): the researcher is read-only; only the operator can propose side effects. Arguments are Pydantic models with `extra="forbid"`, enums for severity, service and channel, and length limits; validated before approval and again before execution. Notifications go to a fixed set of internal channels, never to free-form recipients. |
| Excessive autonomy | Every side-effecting call pauses the run (`interrupt()`). Approval binds to the call ids *and* arguments the reviewer saw (`test_approval_is_bound_to_the_reviewed_arguments`). Rejection stops the run. A step budget and an invalid-turn limit escalate instead of looping. |

Approvals cannot come from a model: the resume value is built by the worker from a row in
`escalation_decisions`, which only the API writes, for an authenticated `reviewer`, for the currently pending
escalation id, once.

Residual risk: all components share one PostgreSQL role. A separate role per component (the API cannot write
`tickets`, the worker cannot write `api_tokens`) would narrow the blast radius of a code-execution bug.

## LLM02 Sensitive information disclosure (2025: LLM02)

* API keys and the database password are read from environment variables into `SecretStr` and are never placed
  in prompts. A logging filter redacts their values from every log record and traceback
  (`athena.logging_setup`). vcrpy cassettes are stored without `authorization` or `x-api-key` headers.
* Reviewer tokens are random 256-bit values shown once by the CLI; only their SHA-256 hash is stored.
* Spans carry metadata (model, token counts, tool names), not prompt or tool content.
* Every host port binds to 127.0.0.1.

Residual risk: any authenticated user can read every run, including model output stored in `audit_log`.

## LLM04 Supply chain (2025: LLM03)

* Direct Python dependencies are pinned with `==`; `uv.lock` pins every transitive package with its PyPI
  sha256 hash, and the image installs with `uv sync --frozen`.
* Every container image is pinned to a tag and a digest (`tests/unit/test_pins.py` enforces both).
* Model IDs are pinned snapshots (`gpt-6.2-sol`, `claude-sonnet-5-6`; Anthropic documents dateless IDs as
  pinned snapshots).
* Cassettes are loaded with vcrpy's safe YAML loader (vcrpy 8.2.1 and later).

Residual risk: no automated vulnerability scan of the lock file or images.

## LLM05 Data and model poisoning (2025: LLM04)

* The knowledge base is loaded only from `knowledge/*.md` in the repository at start-up. Agents have no tool
  that writes to it.
* Long-term memory is written only for runs that complete, which means every side effect in them was approved.
  Rejected and failed runs are not remembered. Each memory entry is keyed by run id, so its provenance is
  traceable to the audit log.
* Memory is read back through `search_memory`, so it arrives as untrusted data (LLM01).

Residual risk: an approved run can still store a misleading summary.

## LLM06 Unbounded consumption (2025: LLM10)

Step budget per approval window (`ATHENA_MAX_STEPS`, default 12), `recursion_limit` backstop, `max_output_tokens`
per call, per-call timeouts, three bounded retries, Celery soft and hard time limits, bounded task retries,
4000-character task limit, tool results truncated to 8000 characters. Residual risk: no per-user rate limit.

## LLM07 Misinformation (2025: LLM09)

The researcher is asked to cite document ids, the UI labels final answers as model output, and no action happens
without a human reading its exact arguments.

## LLM08 Hidden context exposure (2025: LLM07 System prompt leakage)

System prompts contain no secrets, credentials or authorization rules; they are in the repository. Authorization
is enforced in code (API roles, allowlists, approval binding), so a leaked prompt gives an attacker nothing to
bypass.

## LLM09 Vector and embedding weaknesses (2025: LLM08)

Single-tenant collections, embeddings computed locally (no text sent to a third party for embedding), retrieved
text treated as untrusted. Residual risk: no per-document access control; any agent search sees every document.

## LLM10 Improper output handling (2025: LLM05)

Model output is never executed or interpolated: tool arguments are validated and passed to PostgreSQL as query
parameters. The Streamlit console renders model output and tool data with `st.text`, `st.code` and `st.json`,
never as Markdown or HTML, so injected content cannot add links or images that leak data when rendered.
