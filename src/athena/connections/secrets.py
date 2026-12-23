"""Encryption at rest for API keys users add in the console.

The Fernet key comes from ``ATHENA_SECRETS_KEY`` or, when that is unset, from a key file the migrate job creates
in a private volume (``ATHENA_SECRETS_KEY_FILE``). No key is built into the code or the image.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from athena.config import Settings


class SecretsUnavailable(RuntimeError):
    """No encryption key is configured, so stored API keys cannot be read or written."""


def ensure_key_file(path: Path) -> bool:
    """Create the key file if missing (owner read/write only). Returns True when a new key was written."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(Fernet.generate_key())
    return True


def _load_key(settings: Settings) -> bytes:
    if settings.secrets_key is not None and settings.secrets_key.get_secret_value():
        return settings.secrets_key.get_secret_value().encode()
    path = settings.secrets_key_file
    if path.exists():
        return path.read_bytes().strip()
    raise SecretsUnavailable(
        f"no encryption key: set ATHENA_SECRETS_KEY or create {path} (python -m athena.cli migrate does)"
    )


@lru_cache(maxsize=4)
def _fernet(key: bytes) -> Fernet:
    return Fernet(key)


def encrypt(settings: Settings, plaintext: str) -> str:
    return _fernet(_load_key(settings)).encrypt(plaintext.encode()).decode()


def decrypt(settings: Settings, token: str) -> str:
    try:
        return _fernet(_load_key(settings)).decrypt(token.encode()).decode()
    except InvalidToken as exc:
        raise SecretsUnavailable("a stored API key cannot be decrypted with the current key") from exc


def hint(api_key: str) -> str:
    """What the console may show of a key: its last four characters."""
    return f"…{api_key[-4:]}" if len(api_key) >= 8 else "…"
