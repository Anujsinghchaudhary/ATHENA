"""Operational commands: ``python -m athena.cli {migrate,create-token,purge-guests}``."""

from __future__ import annotations

import argparse
import logging
import sys

from athena.auth.identity import USERNAME
from athena.config import Settings, get_settings
from athena.console_token import retire_console_token
from athena.db import create_pool, migrate
from athena.logging_setup import configure_logging
from athena.repository import Repository

log = logging.getLogger("athena.cli")


def _migrate(_: argparse.Namespace) -> int:
    settings = get_settings()
    migrate(settings)
    if settings.secrets_key is None or not settings.secrets_key.get_secret_value():
        from athena.connections.secrets import ensure_key_file

        if ensure_key_file(settings.secrets_key_file):
            log.info("created the encryption key for stored API keys at %s", settings.secrets_key_file)
    _retire_console_token(settings)
    from athena.memory import ChromaMemory  # imported here: loads the embedding model

    count = ChromaMemory(settings).seed_knowledge(settings.knowledge_dir)
    log.info("knowledge base seeded with %d documents", count)
    return 0


def _retire_console_token(settings: Settings) -> None:
    """Revoke the token the console used to sign everyone in with, if it is still on disk."""
    pool = create_pool(settings, min_size=1, max_size=1, name="athena-cli")
    try:
        retired = retire_console_token(Repository(pool), settings.console_token_file)
    finally:
        pool.close()
    if retired:
        log.info("retired the console's automatic sign-in token")


def _create_token(args: argparse.Namespace) -> int:
    if not USERNAME.fullmatch(args.username):
        print("invalid --username: use 1-100 letters, digits, '.', '_', '@' or '-', starting with a letter or "
              "digit", file=sys.stderr)
        return 2
    pool = create_pool(get_settings(), min_size=1, max_size=1, name="athena-cli")
    try:
        token = Repository(pool).create_token(args.username, args.role)
    finally:
        pool.close()
    # Printed once to stdout for the operator; only its SHA-256 hash is stored.
    print(token)
    return 0


def _purge_guests(_: argparse.Namespace) -> int:
    from athena.cleanup import purge_guests
    from athena.memory import ChromaMemory

    settings = get_settings()
    pool = create_pool(settings, min_size=1, max_size=2, name="athena-cli")
    try:
        result = purge_guests(settings, pool, ChromaMemory(settings))
    finally:
        pool.close()
    print(f"purged {result.guests} guests, {result.runs} runs")
    return 0


def main(argv: list[str] | None = None) -> int:
    configure_logging(get_settings())
    parser = argparse.ArgumentParser(prog="athena")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="create tables and seed the knowledge base").set_defaults(fn=_migrate)
    token = sub.add_parser("create-token", help="issue an API token (printed once)")
    token.add_argument("--username", required=True)
    token.add_argument("--role", choices=["requester", "reviewer"], required=True)
    token.set_defaults(fn=_create_token)
    sub.add_parser("purge-guests", help="delete the data of guests whose sessions ended").set_defaults(
        fn=_purge_guests)
    args = parser.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
