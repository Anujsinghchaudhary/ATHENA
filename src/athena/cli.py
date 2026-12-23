"""Operational commands: ``python -m athena.cli {migrate,create-token}``."""

from __future__ import annotations

import argparse
import logging
import sys

from athena.config import get_settings
from athena.db import create_pool, migrate
from athena.logging_setup import configure_logging
from athena.repository import Repository

log = logging.getLogger("athena.cli")


def _migrate(_: argparse.Namespace) -> int:
    settings = get_settings()
    migrate(settings)
    from athena.memory import ChromaMemory  # imported here: loads the embedding model

    count = ChromaMemory(settings).seed_knowledge(settings.knowledge_dir)
    log.info("knowledge base seeded with %d documents", count)
    return 0


def _create_token(args: argparse.Namespace) -> int:
    pool = create_pool(get_settings(), min_size=1, max_size=1, name="athena-cli")
    try:
        token = Repository(pool).create_token(args.username, args.role)
    finally:
        pool.close()
    # Printed once to stdout for the operator; only its SHA-256 hash is stored.
    print(token)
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
    args = parser.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    sys.exit(main())
