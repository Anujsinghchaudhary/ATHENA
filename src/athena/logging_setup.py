"""Logging with secret redaction. Secrets are read from settings and never written to logs."""

from __future__ import annotations

import logging
import sys
from urllib.parse import urlsplit

from athena.config import Settings

_FORMAT = "%(asctime)s %(levelname)s %(processName)s %(name)s: %(message)s"
# vcrpy logs whole request and response bodies at INFO; HTTP clients log every request.
_QUIET = ("vcr", "httpx", "httpx2", "httpcore", "httpcore2", "chromadb.telemetry", "openai", "anthropic")


class RedactSecrets(logging.Filter):
    def __init__(self, secrets: list[str]) -> None:
        super().__init__()
        self._secrets = sorted({s for s in secrets if s and len(s) >= 6}, key=len, reverse=True)

    def filter(self, record: logging.LogRecord) -> bool:
        if not self._secrets:
            return True
        message = record.getMessage()
        redacted = message
        for secret in self._secrets:
            redacted = redacted.replace(secret, "[REDACTED]")
        if redacted != message:
            record.msg, record.args = redacted, ()
        if record.exc_info and record.exc_info[1] is not None:
            text = logging.Formatter().formatException(record.exc_info)
            for secret in self._secrets:
                text = text.replace(secret, "[REDACTED]")
            record.exc_text, record.exc_info = text, None
        return True


def secret_values(settings: Settings) -> list[str]:
    values: list[str] = []
    for secret in (settings.openai_api_key, settings.anthropic_api_key):
        if secret is not None:
            values.append(secret.get_secret_value())
    password = urlsplit(settings.database_url.get_secret_value()).password
    if password:
        values.append(password)
    return values


def install_redaction(settings: Settings, logger: logging.Logger | None = None) -> None:
    """Add the redaction filter to every handler of ``logger`` (root by default) and quiet noisy libraries."""
    target = logger or logging.getLogger()
    redactor = RedactSecrets(secret_values(settings))
    for handler in target.handlers:
        handler.filters = [f for f in handler.filters if not isinstance(f, RedactSecrets)]
        handler.addFilter(redactor)
    for name in _QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)


def configure_logging(settings: Settings, level: int = logging.INFO) -> None:
    """For processes that do not configure logging themselves (API, CLI). Celery workers use their own."""
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter(_FORMAT))
        root.addHandler(handler)
    root.setLevel(level)
    install_redaction(settings)
