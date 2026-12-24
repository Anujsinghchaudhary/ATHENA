"""Runtime configuration. Every value comes from environment variables; secrets use ``SecretStr``."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ProviderName = Literal["openai", "anthropic"]
LLMMode = Literal["live", "replay", "record"]
IMAGE_MAX_BYTES_CEILING = 20_971_520  # the largest ATHENA_IMAGE_MAX_BYTES; bounds request validation in athena.api


class Settings(BaseSettings):
    """ATHENA settings. Application values use the ``ATHENA_`` prefix; provider keys use their usual names."""

    model_config = SettingsConfigDict(env_prefix="ATHENA_", extra="ignore", populate_by_name=True)

    # Infrastructure
    database_url: SecretStr = Field(
        default=SecretStr("postgresql://athena@localhost:5432/athena"),
        description="libpq connection string. It contains the database password, so it is a secret.",
    )
    redis_url: str = "redis://localhost:6379/0"
    chroma_host: str = "localhost"
    chroma_port: int = 8000
    otlp_traces_endpoint: str | None = Field(
        default=None, description="OTLP/HTTP traces endpoint, e.g. http://jaeger:4318/v1/traces. Unset disables export."
    )
    service_name: str = "athena"

    # LLM providers
    llm_mode: LLMMode = Field(
        default="live",
        description="live: call the provider APIs. replay: serve LLM HTTP calls from vcrpy cassettes only. "
        "record: call the APIs and append new interactions to the cassettes.",
    )
    cassette_dir: Path = Path("tests/cassettes/llm")
    default_provider: ProviderName = "openai"
    openai_model: str = "gpt-6.2-sol"
    openai_reasoning_effort: Literal["none", "low", "medium", "high", "xhigh"] = "medium"
    anthropic_model: str = "claude-sonnet-5-6"
    anthropic_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    openai_api_key: SecretStr | None = Field(default=None, validation_alias="OPENAI_API_KEY")
    anthropic_api_key: SecretStr | None = Field(default=None, validation_alias="ANTHROPIC_API_KEY")
    llm_timeout_s: float = 90.0
    llm_max_attempts: int = Field(default=3, ge=1, le=6)
    llm_max_output_tokens: int = 8192

    # Tools
    tool_timeout_s: float = 15.0
    tool_max_attempts: int = Field(default=3, ge=1, le=6)
    knowledge_top_k: int = 3
    memory_top_k: int = 3
    knowledge_dir: Path = Path("knowledge")

    # Graph limits
    max_steps: int = Field(default=12, ge=2, le=100)
    max_invalid_streak: int = Field(default=2, ge=1, le=10)
    max_task_chars: int = 4000

    # Images attached to a task or a reply (athena.images). The bytes stay in PostgreSQL; graph state holds references.
    image_max_bytes: int = Field(default=5_242_880, ge=1024, le=IMAGE_MAX_BYTES_CEILING,
                                 description="Largest accepted image file, before normalization.")
    image_max_per_message: int = Field(default=4, ge=1, le=16)
    image_max_pixels: int = Field(default=40_000_000, ge=10_000, le=100_000_000,
                                  description="Width x height read from the header; larger images are never decoded.")
    image_max_edge: int = Field(default=1568, ge=64, le=8192,
                                description="Images are downscaled so their long edge is at most this many pixels.")
    image_max_in_context: int = Field(default=8, ge=0, le=32,
                                      description="Newest images sent to the model per call; older ones are omitted.")

    # Celery
    task_soft_time_limit_s: int = 900
    task_time_limit_s: int = 960
    broker_visibility_timeout_s: int = Field(
        default=1200, description="Must exceed task_time_limit_s, or Redis redelivers tasks that are still running."
    )
    task_max_retries: int = 5
    task_retry_delay_s: int = 5
    worker_soft_shutdown_timeout_s: float = 10.0

    # UI
    api_url: str = "http://localhost:8000"
    # Legacy: the console used to sign itself in with the token in this file. The migrate job revokes that token
    # and deletes the file (see athena.console_token).
    console_token_file: Path = Path("/var/lib/athena-console/console.token")

    # Access: guests, Google sign-in, admins and daily limits on shared models (see athena.auth)
    google_client_id: str = Field(default="", description="OAuth client ID; ID tokens must carry it as aud.")
    google_jwks_url: str = "https://www.googleapis.com/oauth2/v3/certs"
    admin_emails: str = Field(default="", description="Comma-separated verified Google emails that are admins.")
    guest_daily_runs: int = Field(default=5, ge=0)
    user_daily_runs: int = Field(default=20, ge=0)
    session_ttl_hours: float = Field(default=24, gt=0, le=720)
    guest_retention_hours: float = Field(default=24, ge=0)

    # API connections added in the console
    secrets_key: SecretStr | None = Field(
        default=None, description="Fernet key for stored API keys. Unset: read secrets_key_file."
    )
    secrets_key_file: Path = Path("/var/lib/athena-secrets/fernet.key")
    connection_timeout_s: float = 15.0
    # Installing a skill from GitHub (athena.skills.fetch_github_skill).
    skill_fetch_timeout_s: float = 15.0

    # Fault injection for the crash-resume test. Unset in normal operation.
    fault_hold_after_tool: str | None = Field(
        default=None, description="After this tool commits a fresh execution, sleep fault_hold_seconds (test hook)."
    )
    fault_hold_seconds: float = 120.0

    def admin_email_set(self) -> frozenset[str]:
        """The admin emails, lowercased, without blanks."""
        return frozenset(part.strip().lower() for part in self.admin_emails.split(",") if part.strip())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
