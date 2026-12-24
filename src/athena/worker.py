"""Celery app. ``athena.advance_run`` (idempotent, safe to redeliver) and the hourly ``athena.purge_guests``.

Start with: ``celery -A athena.worker:celery_app worker --queues athena -B`` (``-B`` runs the hourly schedule).
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from celery import Task
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import (
    after_setup_logger,
    after_setup_task_logger,
    worker_process_init,
    worker_process_shutdown,
    worker_ready,
)

from athena.cleanup import purge_guests
from athena.config import get_settings
from athena.db import connect, is_run_locked
from athena.logging_setup import install_redaction
from athena.queue import ADVANCE_RUN, PURGE_GUESTS, QUEUE, enqueue_advance, make_celery
from athena.runner import RetryableRunError, RunBusy, Runtime
from athena.tracing import flush_tracing, init_tracing

log = logging.getLogger(__name__)
settings = get_settings()

celery_app = make_celery(settings)
celery_app.conf.update(
    # Acknowledge after the task finishes, so a message whose worker dies is delivered again.
    task_acks_late=True,
    # When a pool child dies mid-task, requeue (reject) instead of acknowledging ...
    task_reject_on_worker_lost=True,
    # ... and prefer a bounded re-send (counts toward max_retries) so a task that kills its child cannot loop.
    task_retry_on_worker_lost=True,
    # One message per child at a time: long tasks are not hoarded by one worker.
    worker_prefetch_multiplier=1,
    task_soft_time_limit=settings.task_soft_time_limit_s,
    task_time_limit=settings.task_time_limit_s,
    # Cancel late-ack tasks when the broker connection drops; Redis will redeliver them anyway.
    worker_cancel_long_running_tasks_on_connection_loss=True,
    # On SIGTERM (REMAP_SIGTERM=SIGQUIT), give tasks this long, then requeue unacknowledged messages.
    worker_soft_shutdown_timeout=settings.worker_soft_shutdown_timeout_s,
    worker_enable_soft_shutdown_on_idle=True,
    # Embedded beat (worker -B): delete the data of guests who are gone (athena.cleanup).
    beat_schedule={"purge-guests": {"task": PURGE_GUESTS, "schedule": 3600.0, "options": {"queue": QUEUE}}},
)

_runtime: Runtime | None = None


def runtime() -> Runtime:
    global _runtime
    if _runtime is None:
        _runtime = Runtime(settings)
    return _runtime


@after_setup_logger.connect
@after_setup_task_logger.connect
def _redact_logs(logger: logging.Logger, **_: Any) -> None:
    # Celery owns worker logging; attach the secret redaction filter to its handlers.
    install_redaction(settings, logger)
    install_redaction(settings)


@worker_process_init.connect
def _init_child(**_: Any) -> None:
    # Pool children are forked: open connections and the tracing exporter thread after the fork.
    init_tracing(settings, "worker")
    runtime()


@worker_process_shutdown.connect
def _shutdown_child(**_: Any) -> None:
    flush_tracing()
    if _runtime is not None:
        _runtime.close()


@worker_ready.connect
def _recover_orphaned_runs(**_: Any) -> None:
    """Re-enqueue runs that were queued or running when a worker died.

    Without this, a run whose whole worker was killed resumes only after the Redis visibility timeout. A run
    whose advisory lock is free has no live executor, so re-enqueueing it is safe; duplicates are no-ops.
    """
    try:
        with connect(settings) as conn:
            rows = conn.execute(
                "SELECT id::text AS id, status FROM runs WHERE status IN ('queued', 'running') ORDER BY created_at"
            ).fetchall()
            for row in rows:
                if is_run_locked(conn, row["id"]):
                    continue
                trigger = f"recover:{uuid.uuid4().hex[:12]}"
                enqueue_advance(celery_app, row["id"], trigger)
                conn.execute(
                    "INSERT INTO audit_log (run_id, actor, event, data) VALUES (%s, 'system:worker', "
                    "'run_recovery_enqueued', jsonb_build_object('trigger', %s::text, 'status', %s::text))",
                    (row["id"], trigger, row["status"]),
                )
                log.warning("re-enqueued orphaned run %s (status %s)", row["id"], row["status"])
    except Exception:  # noqa: BLE001 - recovery must not stop the worker from starting
        log.exception("orphaned-run recovery scan failed")


@celery_app.task(
    name=ADVANCE_RUN,
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    max_retries=settings.task_max_retries,
    default_retry_delay=settings.task_retry_delay_s,
)
def advance_run(self: Task, run_id: str, trigger: str) -> str:
    rt = runtime()
    try:
        return rt.runner.advance(run_id, trigger)
    except RunBusy as exc:
        # A live worker is executing this run. Check again shortly; give up quietly if it stays busy,
        # because that worker will finish or, if it dies, recovery re-enqueues the run.
        if self.request.retries >= self.max_retries:
            log.info("run %s still busy after %s checks; leaving it to the lock holder", run_id, self.request.retries)
            return "busy"
        raise self.retry(countdown=2) from exc
    except (RetryableRunError, SoftTimeLimitExceeded) as exc:
        if self.request.retries >= self.max_retries:
            rt.runner.fail(run_id, f"gave up after {self.request.retries} retries: {exc}")
            return "failed"
        countdown = settings.task_retry_delay_s * (2**self.request.retries)
        log.warning("run %s: transient failure (%s); retry in %ss", run_id, exc, countdown)
        raise self.retry(countdown=countdown) from exc
    except Exception as exc:  # noqa: BLE001 - a bug must not leave the run stuck in "running"
        log.exception("run %s failed", run_id)
        rt.runner.fail(run_id, f"{type(exc).__name__}: {exc}")
        return "failed"
    finally:
        flush_tracing()

@celery_app.task(name=PURGE_GUESTS, acks_late=False)
def purge_guests_task() -> dict[str, int]:
    rt = runtime()
    result = purge_guests(settings, rt.pool, rt.memory)
    return {"guests": result.guests, "runs": result.runs}


__all__ = ["ADVANCE_RUN", "PURGE_GUESTS", "QUEUE", "advance_run", "celery_app", "purge_guests_task"]
