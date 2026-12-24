"""Start the console, with Google sign-in when its four settings are present.

Streamlit reads OAuth settings only from ``secrets.toml``. This launcher writes ``~/.streamlit/secrets.toml``
(owner-only) from the environment when ``ATHENA_GOOGLE_CLIENT_ID``, ``ATHENA_GOOGLE_CLIENT_SECRET``,
``ATHENA_AUTH_COOKIE_SECRET`` (32 characters or more) and ``ATHENA_AUTH_REDIRECT_URI`` are all set, removes a stale
file otherwise, then runs ``streamlit run`` with the given arguments. Values are never logged.

Usage: ``python -m athena.ui.launch src/athena/ui/app.py --server.port=8501 ...``
"""

from __future__ import annotations

import json
import logging
import os
import sys
from collections.abc import Mapping
from pathlib import Path

log = logging.getLogger("athena.ui.launch")

# [auth] key -> environment variable
AUTH_ENV = {
    "client_id": "ATHENA_GOOGLE_CLIENT_ID",
    "client_secret": "ATHENA_GOOGLE_CLIENT_SECRET",
    "cookie_secret": "ATHENA_AUTH_COOKIE_SECRET",
    "redirect_uri": "ATHENA_AUTH_REDIRECT_URI",
}
GOOGLE_METADATA_URL = "https://accounts.google.com/.well-known/openid-configuration"
MIN_COOKIE_SECRET = 32


def auth_secrets_toml(env: Mapping[str, str]) -> str | None:
    """The ``[auth]`` section for Google, or None when the settings are incomplete."""
    values = {key: env.get(name, "").strip() for key, name in AUTH_ENV.items()}
    missing = [AUTH_ENV[key] for key, value in values.items() if not value]
    if missing:
        if len(missing) < len(AUTH_ENV):  # partly configured: say what is missing (names only)
            log.warning("Google sign-in is off: %s not set", ", ".join(missing))
        return None
    if len(values["cookie_secret"]) < MIN_COOKIE_SECRET:
        log.warning("Google sign-in is off: ATHENA_AUTH_COOKIE_SECRET needs at least %d characters",
                    MIN_COOKIE_SECRET)
        return None
    # json.dumps produces a valid TOML basic string (quotes and backslashes escaped).
    lines = ["[auth]", *(f"{key} = {json.dumps(value)}" for key, value in values.items()),
             f"server_metadata_url = {json.dumps(GOOGLE_METADATA_URL)}",
             'expose_tokens = ["id"]']
    return "\n".join(lines) + "\n"


def write_auth_secrets(env: Mapping[str, str], path: Path) -> bool:
    """Write (atomically, owner-only) or remove the secrets file. True when Google sign-in is configured."""
    content = auth_secrets_toml(env)
    if content is None:
        path.unlink(missing_ok=True)
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
    os.replace(tmp, path)
    return True


def main(argv: list[str]) -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if write_auth_secrets(os.environ, Path.home() / ".streamlit" / "secrets.toml"):
        log.info("Google sign-in is on")
    os.execvp(sys.executable, [sys.executable, "-m", "streamlit", "run", *argv])


if __name__ == "__main__":
    main(sys.argv[1:])
