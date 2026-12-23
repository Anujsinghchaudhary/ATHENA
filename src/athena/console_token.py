"""The console's own API token, so people who open the console never handle an ATHENA token.

The migrate job keeps a reviewer token for ``ATHENA_CONSOLE_USERNAME`` in ``ATHENA_CONSOLE_TOKEN_FILE`` (a private
volume that only the migrate job and the console mount). The console reads it and signs in on its own. The API
still requires a bearer token on every request; only the person who can reach the console port uses this one.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Protocol

CONSOLE_ROLE = "reviewer"


class TokenStore(Protocol):
    def resolve_token(self, token: str) -> dict[str, Any] | None: ...

    def create_token(self, username: str, role: str) -> str: ...


def read_token(path: Path) -> str | None:
    """The token in ``path``, or None when the file is missing or empty."""
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return token or None


def _write_private(path: Path, token: str) -> None:
    """Replace ``path`` atomically with an owner-only file holding ``token``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token)
    os.replace(tmp, path)


def ensure_console_token(store: TokenStore, path: Path, username: str) -> bool:
    """Keep a valid console token in ``path``. Returns True when a new token was issued.

    An existing token is kept while it still resolves to ``username`` as a reviewer, so restarts do not pile up
    tokens. A missing, revoked or mismatched one (for example after the database volume was reset) is replaced.
    """
    current = read_token(path)
    if current is not None:
        row = store.resolve_token(current)
        if row is not None and row.get("username") == username and row.get("role") == CONSOLE_ROLE:
            return False
    _write_private(path, store.create_token(username, CONSOLE_ROLE))
    return True
