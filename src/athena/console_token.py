"""Retire the console's former automatic sign-in token.

Earlier versions had the migrate job keep a reviewer token in ``ATHENA_CONSOLE_TOKEN_FILE`` and the console signed
everyone in with it. Visitors are now guests (see athena.auth), so the migrate job revokes that exact token and
deletes the file. Nothing else about the old token's user (its runs, other tokens) changes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Protocol


class TokenRevoker(Protocol):
    def revoke_token(self, token: str) -> bool: ...


def read_token(path: Path) -> str | None:
    """The token in ``path``, or None when the file is missing or empty."""
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    return token or None


def retire_console_token(store: TokenRevoker, path: Path) -> bool:
    """Revoke the token in ``path`` and delete the file. Returns False when there was no token."""
    token = read_token(path)
    if token is None:
        return False
    store.revoke_token(token)
    path.unlink(missing_ok=True)
    return True
