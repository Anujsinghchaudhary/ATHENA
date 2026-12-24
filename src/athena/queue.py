"""Celery application shared by producers (API, recovery scan) and the worker."""

from __future__ import annotations

from celery import Celery

from athena.config import Settings

QUEUE = "athena"
ADVANCE_RUN = "athena.advance_run"
PURGE_GUESTS = "athena.purge_guests"


def make_celery(settings: Settings) -> Celery:
    if settings.broker_visibility_timeout_s <= settings.task_time_limit_s:
        raise RuntimeError("ATHENA_BROKER_VISIBILITY_TIMEOUT_S must be larger than ATHENA_TASK_TIME_LIMIT_S")
    app = Celery("athena", broker=settings.redis_url)
    app.conf.update(
        task_default_queue=QUEUE,
        task_serializer="json",
        accept_content=["json"],
        task_ignore_result=True,
        # Redis redelivers unacknowledged messages after this many seconds. It must exceed the hard time limit.
        # Producers and consumers use the same value: with several values on one broker the shortest wins.
        broker_transport_options={"visibility_timeout": settings.broker_visibility_timeout_s},
        visibility_timeout=settings.broker_visibility_timeout_s,
        broker_connection_retry_on_startup=True,
    )
    return app


def enqueue_advance(app: Celery, run_id: str, trigger: str) -> None:
    app.send_task(ADVANCE_RUN, args=[run_id, trigger], queue=QUEUE)
