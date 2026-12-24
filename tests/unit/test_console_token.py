"""Retiring the console's former automatic sign-in token, and the CLI's username check."""

from __future__ import annotations

import pytest

from athena import cli
from athena.console_token import read_token, retire_console_token


class FakeTokens:
    def __init__(self) -> None:
        self.revoked: list[str] = []

    def revoke_token(self, token: str) -> bool:
        self.revoked.append(token)
        return True


def test_revokes_the_token_in_the_file_and_deletes_the_file(tmp_path):
    path = tmp_path / "console.token"
    path.write_text("old-console-token\n", encoding="utf-8")
    store = FakeTokens()
    assert retire_console_token(store, path) is True
    assert store.revoked == ["old-console-token"]
    assert not path.exists()


@pytest.mark.parametrize("content", [None, "", "  \n"])
def test_missing_or_empty_files_are_a_no_op(tmp_path, content):
    path = tmp_path / "console.token"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    store = FakeTokens()
    assert retire_console_token(store, path) is False
    assert store.revoked == []


def test_read_token_treats_missing_and_empty_files_as_absent(tmp_path):
    path = tmp_path / "console.token"
    assert read_token(path) is None
    path.write_text("  \n", encoding="utf-8")
    assert read_token(path) is None


@pytest.mark.parametrize("username", ["guest:x", "google:1", "a b"])
def test_create_token_refuses_reserved_usernames_without_touching_the_database(monkeypatch, capsys, username):
    def no_database(*args, **kwargs):
        raise AssertionError("create-token must not open the database for an invalid username")

    monkeypatch.setattr(cli, "create_pool", no_database)
    assert cli.main(["create-token", "--username", username, "--role", "reviewer"]) == 2
    assert "invalid --username" in capsys.readouterr().err
