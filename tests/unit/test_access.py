"""The access policy: identities, run visibility, daily limits."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from athena.auth import identity
from athena.config import Settings

ADMINS = frozenset({"boss@example.com"})


def session_row(kind="google", username="google:1", email="boss@example.com", verified=True, name="Boss"):
    return {"username": username, "kind": kind, "email": email, "email_verified": verified, "display_name": name}


def test_cli_reviewer_tokens_are_admins_and_requesters_are_not():
    reviewer = identity.from_token_row({"username": "alice", "role": "reviewer"})
    requester = identity.from_token_row({"username": "bob", "role": "requester"})
    assert (reviewer.kind, reviewer.is_admin, reviewer.role) == ("token", True, "reviewer")
    assert (requester.is_admin, requester.role) == (False, "requester")


def test_google_admin_needs_a_verified_listed_email():
    assert identity.from_session_row(session_row(), ADMINS).is_admin
    assert identity.from_session_row(session_row(email="BOSS@example.com"), ADMINS).is_admin
    assert not identity.from_session_row(session_row(verified=False), ADMINS).is_admin
    user = identity.from_session_row(session_row(email="other@example.com"), ADMINS)
    assert (user.is_admin, user.role, user.display_name) == (False, "user", "Boss")


def test_guests_are_never_admins():
    guest = identity.from_session_row(session_row(kind="guest", username="guest:abc", email=None), ADMINS)
    assert (guest.kind, guest.role, guest.is_admin) == ("guest", "guest", False)


def test_new_guest_usernames_are_unique_and_prefixed():
    first, second = identity.new_guest_username(), identity.new_guest_username()
    assert first.startswith("guest:") and second.startswith("guest:") and first != second


def test_runs_are_visible_to_their_creator_and_admins():
    run = {"created_by": "guest:a"}
    guest_a = identity.Identity("guest:a", "guest", "guest", False)
    guest_b = identity.Identity("guest:b", "guest", "guest", False)
    admin = identity.Identity("alice", "token", "reviewer", True)
    assert identity.can_see_run(guest_a, run)
    assert not identity.can_see_run(guest_b, run)
    assert identity.can_see_run(admin, run)


def test_daily_limits_by_kind():
    settings = Settings(guest_daily_runs=5, user_daily_runs=20)
    assert identity.daily_limit(identity.Identity("guest:a", "guest", "guest", False), settings) == 5
    assert identity.daily_limit(identity.Identity("google:1", "google", "user", False), settings) == 20
    assert identity.daily_limit(identity.Identity("google:1", "google", "admin", True), settings) == 20
    assert identity.daily_limit(identity.Identity("alice", "token", "reviewer", True), settings) is None


def test_quota_resets_at_the_next_utc_midnight():
    assert identity.quota_resets_at(datetime(2026, 12, 24, 23, 59, tzinfo=UTC)) == datetime(2026, 12, 25, tzinfo=UTC)
    ist = timezone(timedelta(hours=5, minutes=30))
    assert identity.quota_resets_at(datetime(2026, 12, 25, 2, 0, tzinfo=ist)) == datetime(2026, 12, 25, tzinfo=UTC)


def test_limit_message_points_guests_to_google_only_when_available():
    guest = identity.Identity("guest:a", "guest", "guest", False)
    user = identity.Identity("google:1", "google", "user", False)
    assert "Sign in with Google for 20 a day" in identity.limit_message(guest, 5, 20)
    assert "Google" not in identity.limit_message(guest, 5, None)
    assert "Google" not in identity.limit_message(user, 20, 20)
    assert "own API key" in identity.limit_message(user, 20, 20)


@pytest.mark.parametrize("name", ["alice", "maya.chen", "ops-bot_1", "a@b.c"])
def test_cli_usernames_accept_plain_names(name):
    assert identity.USERNAME.fullmatch(name)


@pytest.mark.parametrize("name", ["guest:x", "google:1", "", "-lead", "a b", "x" * 101])
def test_cli_usernames_refuse_reserved_and_odd_names(name):
    assert not identity.USERNAME.fullmatch(name)


def test_admin_email_set_is_normalized():
    settings = Settings(admin_emails=" Boss@Example.com, ,ops@example.com ")
    assert settings.admin_email_set() == frozenset({"boss@example.com", "ops@example.com"})
