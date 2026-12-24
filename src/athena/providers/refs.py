"""Which LLM a run uses, as one string stored with the run and in its graph state.

* ``"openai"`` / ``"anthropic"``: the server's providers configured by environment variables (they honor
  ATHENA_LLM_MODE, so replay mode serves them from cassettes).
* ``"connection:<uuid>/<model id>"``: a provider connection added in the console, with the chosen model. These
  always call the provider: they are credentials a user added to run real tasks.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

SERVER_PROVIDERS = ("openai", "anthropic")
# Accepted by POST /runs only: the API resolves it to a concrete ref, so ``parse`` (and stored runs) never see it.
AUTO = "auto"
_PREFIX = "connection:"


@dataclass(frozen=True)
class ConnectionRef:
    connection_id: str
    model: str


def connection_ref(connection_id: str, model: str) -> str:
    return f"{_PREFIX}{connection_id}/{model}"


def parse(ref: str) -> str | ConnectionRef:
    """Returns the server provider name, or a ConnectionRef. Raises ValueError for anything else."""
    if ref in SERVER_PROVIDERS:
        return ref
    if ref.startswith(_PREFIX):
        connection_id, sep, model = ref.removeprefix(_PREFIX).partition("/")
        if sep and model:
            return ConnectionRef(str(uuid.UUID(connection_id)), model)
    raise ValueError(f"unknown model reference {ref!r}")
