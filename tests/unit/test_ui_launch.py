"""The console launcher writes Streamlit's [auth] secrets only for a complete Google configuration."""

from __future__ import annotations

import os
import stat
import tomllib

import pytest

from athena.ui import launch

COMPLETE = {
    "ATHENA_GOOGLE_CLIENT_ID": "123.apps.googleusercontent.com",
    "ATHENA_GOOGLE_CLIENT_SECRET": 'sec"ret\\with-quotes',
    "ATHENA_AUTH_COOKIE_SECRET": "c" * 48,
    "ATHENA_AUTH_REDIRECT_URI": "http://localhost:8501/oauth2callback",
}


def test_a_complete_configuration_becomes_an_auth_section():
    auth = tomllib.loads(launch.auth_secrets_toml(COMPLETE))["auth"]
    assert auth == {
        "client_id": "123.apps.googleusercontent.com",
        "client_secret": 'sec"ret\\with-quotes',
        "cookie_secret": "c" * 48,
        "redirect_uri": "http://localhost:8501/oauth2callback",
        "server_metadata_url": launch.GOOGLE_METADATA_URL,
        "expose_tokens": ["id"],
    }


@pytest.mark.parametrize("missing", sorted(COMPLETE))
def test_any_missing_value_turns_google_sign_in_off(missing):
    assert launch.auth_secrets_toml({**COMPLETE, missing: ""}) is None


def test_a_short_cookie_secret_turns_google_sign_in_off():
    assert launch.auth_secrets_toml({**COMPLETE, "ATHENA_AUTH_COOKIE_SECRET": "short"}) is None


def test_writes_and_removes_the_secrets_file(tmp_path):
    path = tmp_path / ".streamlit" / "secrets.toml"
    assert launch.write_auth_secrets(COMPLETE, path) is True
    assert tomllib.loads(path.read_text(encoding="utf-8"))["auth"]["client_id"] == COMPLETE["ATHENA_GOOGLE_CLIENT_ID"]
    assert launch.write_auth_secrets({}, path) is False
    assert not path.exists()


def test_warnings_name_missing_variables_but_never_values(caplog):
    launch.auth_secrets_toml({**COMPLETE, "ATHENA_GOOGLE_CLIENT_SECRET": ""})
    assert "ATHENA_GOOGLE_CLIENT_SECRET" in caplog.text
    assert COMPLETE["ATHENA_AUTH_COOKIE_SECRET"] not in caplog.text
    assert COMPLETE["ATHENA_GOOGLE_CLIENT_ID"] not in caplog.text


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_the_secrets_file_is_owner_only(tmp_path):
    path = tmp_path / "secrets.toml"
    launch.write_auth_secrets(COMPLETE, path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
