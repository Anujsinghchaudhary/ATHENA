"""Guest cleanup rules that need no database. The purge itself runs against PostgreSQL in test_access.py."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from athena import cleanup


def test_retention_cutoff_is_now_minus_the_retention_in_utc():
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    assert cleanup.retention_cutoff(now, 24) == datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    assert cleanup.retention_cutoff(now, 0) == now
    ist = timezone(timedelta(hours=5, minutes=30))
    assert cleanup.retention_cutoff(now.astimezone(ist), 1.5).tzinfo == UTC


def test_guests_with_queued_or_running_runs_are_kept():
    assert set(cleanup.ACTIVE_STATUSES) == {"queued", "running"}
    assert "awaiting_approval" not in cleanup.ACTIVE_STATUSES


def test_the_worker_schedules_the_purge_hourly():
    from athena.queue import PURGE_GUESTS
    from athena.worker import celery_app

    entry = celery_app.conf.beat_schedule["purge-guests"]
    assert entry["task"] == PURGE_GUESTS
    assert entry["schedule"] == 3600.0
    assert PURGE_GUESTS in celery_app.tasks


class _RecordingConn:
    def __init__(self) -> None:
        self.statements: list[tuple[str, tuple]] = []

    def execute(self, sql: str, params: tuple = ()):
        self.statements.append((" ".join(sql.split()), params))
        return self

    def fetchall(self) -> list:
        return []


def test_the_purge_deletes_the_guests_skills_and_custom_agents():
    conn = _RecordingConn()
    guests, run_ids = cleanup._delete_guests(conn, ["guest-a"])
    assert (guests, run_ids) == (["guest-a"], [])
    for table in ("skills", "custom_agents"):
        assert (f"DELETE FROM {table} WHERE owner = ANY(%s)", (["guest-a"],)) in conn.statements
