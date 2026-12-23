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
| Secrets (database password, built-in provider keys) | n/a | Environment variables only |
| API connections (provider, base URL, API key) | Partly: entered by a `reviewer`, but the URL and the provider's replies are untrusted | `POST /connections/test`, `POST /connections`; keys are stored encrypted |

The side-effect channels are the `tickets` table and the `notifications` outbox. Nothing else the agents can
reach changes state outside the run. API connections add one more outbound channel, the HTTP calls ATHENA makes
to a provider a reviewer configured; see [API connections](#api-connections) at the end.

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
* Keys saved as API connections are encrypted with Fernet before they reach PostgreSQL. The Fernet key lives in
  `ATHENA_SECRETS_KEY` or in a file on the `athenasecrets` volume (mode 600), which only the `migrate`, `api` and
  `worker` containers mount; the console container does not. No endpoint returns a stored key, only its last four
  characters, and only the worker and the re-verify endpoint decrypt it.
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

## API connections

Reviewers can point ATHENA at any OpenAI-compatible server, so the base URL is the main new input. It is not
an OWASP LLM Top 10 item but it is the risk the feature adds.

| Risk | Control |
| --- | --- |
| Server-side request forgery: a base URL aimed at ATHENA's own services or the cloud metadata endpoint | `athena.connections.urls.normalize` allows only http and https; refuses credentials, query strings and fragments in the URL; refuses `localhost`, the Compose service names and any host that resolves to a loopback, link-local (169.254.0.0/16, including metadata), unspecified, multicast or reserved address, or to an address of a service in `ATHENA_INTERNAL_HOSTS`. The worker checks the URL again when it builds a connection's provider. Neither Verify nor run-time calls follow redirects (the SDKs would by default; `test_connection_providers_do_not_follow_redirects`). `test_internal_urls_are_refused` covers PostgreSQL, the API, loopback, metadata and `file://`. |
| Reading internal responses through error messages | Verify reports fixed messages chosen by status code and never echoes the provider's response body. |
| Key theft from the database or the console | Encrypted at rest (LLM02); the console never receives a stored key. |
| A requester adding a provider that receives every run's prompts | Only `reviewer` users can test, add, re-verify or remove connections (`test_only_reviewers_manage_connections`). Every change is in `audit_log`. |
| A model on a connection behaving worse than the built-in ones | It passes through the same allowlists, schemas, step budget and human approval (LLM03); a run on a connection completes the full approval scenario in `test_a_run_on_a_connected_provider_completes`. |

Residual risks: DNS can change between the check and the request (DNS rebinding), and a provider on the Docker
host (`host.docker.internal`) or on the local network is allowed on purpose, because Ollama and similar servers
run there. Connection models call the provider even in replay mode, so prompts, including tool results, go to
whichever provider a reviewer saved.
