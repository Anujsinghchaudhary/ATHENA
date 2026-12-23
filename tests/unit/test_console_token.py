"""The console's automatic sign-in token: issued once, kept across restarts, replaced when it stops working."""

from __future__ import annotations

import os
import stat
from typing import Any

import pytest

from athena.console_token import CONSOLE_ROLE, ensure_console_token, read_token


class FakeTokens:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.issued = 0

    def create_token(self, username: str, role: str) -> str:
        self.issued += 1
        token = f"token-{self.issued}"
        self.rows[token] = {"username": username, "role": role}
        return token

    def resolve_token(self, token: str) -> dict[str, Any] | None:
        return self.rows.get(token)


def test_issues_a_reviewer_token_when_none_exists(tmp_path):
    store, path = FakeTokens(), tmp_path / "console" / "console.token"
    assert ensure_console_token(store, path, "owner") is True
    token = read_token(path)
    assert store.resolve_token(token) == {"username": "owner", "role": CONSOLE_ROLE}


def test_keeps_a_valid_token_across_restarts(tmp_path):
    store, path = FakeTokens(), tmp_path / "console.token"
    ensure_console_token(store, path, "owner")
    first = read_token(path)
    assert ensure_console_token(store, path, "owner") is False
    assert read_token(path) == first
    assert store.issued == 1


@pytest.mark.parametrize("change", ["revoked", "renamed"])
def test_replaces_a_token_that_no_longer_fits(tmp_path, change):
    store, path = FakeTokens(), tmp_path / "console.token"
    ensure_console_token(store, path, "owner")
    old = read_token(path)
    if change == "revoked":  # for example, the database volume was reset
        store.rows.clear()
        username = "owner"
    else:  # ATHENA_CONSOLE_USERNAME changed
        username = "someone-else"
    assert ensure_console_token(store, path, username) is True
    new = read_token(path)
    assert new != old
    assert store.resolve_token(new)["username"] == username


def test_read_token_treats_missing_and_empty_files_as_absent(tmp_path):
    path = tmp_path / "console.token"
    assert read_token(path) is None
    path.write_text("  \n", encoding="utf-8")
    assert read_token(path) is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_token_file_is_owner_only(tmp_path):
    path = tmp_path / "console.token"
    ensure_console_token(FakeTokens(), path, "owner")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
