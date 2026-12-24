"""Identities and the access policy.

Every caller has one username string, used for ``runs.created_by``, preferences and connection owners:

* CLI tokens (``python -m athena.cli create-token``): the name given there. ``reviewer`` tokens are admins.
* Guests: ``guest:<uuid4 hex>``, a new identity per console session.
* Google users: ``google:<sub>``, stable across devices and sign-ins.

Admins see and decide every run and manage shared connections. Everyone else sees and decides only their own.
Daily limits apply to runs on shared models only (the server's providers and connections an admin shared).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from athena.config import Settings

GUEST_PREFIX = "guest:"
GOOGLE_PREFIX = "google:"
ADMIN_ROLE = "reviewer"

# CLI usernames. No ":" so nobody can mint a guest: or google: identity with create-token.
USERNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,99}")

Kind = Literal["token", "guest", "google"]


@dataclass(frozen=True)
class Identity:
    username: str
    kind: Kind
    role: str  # CLI role (requester / reviewer), "guest", "user" or "admin"
    is_admin: bool
    email: str | None = None
    display_name: str = ""


def new_guest_username() -> str:
    return f"{GUEST_PREFIX}{uuid.uuid4().hex}"


def is_admin_email(email: str | None, verified: bool, admin_emails: frozenset[str]) -> bool:
    return bool(email) and verified and email.strip().lower() in admin_emails


def from_token_row(row: dict[str, Any]) -> Identity:
    role = row["role"]
    return Identity(username=row["username"], kind="token", role=role, is_admin=role == ADMIN_ROLE,
                    display_name=row["username"])


def from_session_row(row: dict[str, Any], admin_emails: frozenset[str]) -> Identity:
    if row["kind"] == "guest":
        return Identity(username=row["username"], kind="guest", role="guest", is_admin=False,
                        display_name="Guest")
    admin = is_admin_email(row.get("email"), bool(row.get("email_verified")), admin_emails)
    return Identity(username=row["username"], kind="google", role="admin" if admin else "user", is_admin=admin,
                    email=row.get("email"), display_name=row.get("display_name") or row.get("email") or "")


def can_see_run(identity: Identity, run: dict[str, Any]) -> bool:
    """Seeing a run also means deciding it: its creator and admins may do both."""
    return identity.is_admin or run["created_by"] == identity.username


def daily_limit(identity: Identity, settings: Settings) -> int | None:
    """Runs a day on shared models; None means unlimited (CLI tokens)."""
    if identity.kind == "guest":
        return settings.guest_daily_runs
    if identity.kind == "google":
        return settings.user_daily_runs
    return None


def quota_resets_at(now: datetime) -> datetime:
    """The next 00:00 UTC after ``now``."""
    day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return day + timedelta(days=1)


def limit_message(identity: Identity, limit: int, google_daily_runs: int | None) -> str:
    """The 429 text. ``google_daily_runs`` is the signed-in limit, or None when Google sign-in is off."""
    runs = "run" if limit == 1 else "runs"
    head = f"You have used today's {limit} free {runs} on shared models."
    if identity.kind == "guest" and google_daily_runs is not None:
        return (f"{head} Sign in with Google for {google_daily_runs} a day, or add your own API key. "
                "The limit resets at 00:00 UTC.")
    return f"{head} Add your own API key to keep going. The limit resets at 00:00 UTC."
