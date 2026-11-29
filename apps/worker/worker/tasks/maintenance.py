"""Sweeper for abandoned work (Phase 5c, ADR-013).

`sweep` does two things:

1. Fails RUNNING runs claimed longer ago than `stale_running_seconds`
   (worker lost) as READ_TIMEOUT / retryable, through the normal
   `finish_run` path, so they retry or dead-letter like any failure.
2. Republishes QUEUED runs whose start time passed more than
   `stale_queued_grace_seconds` ago (message never delivered). This
   changes no state; a duplicate message is harmless (claim CAS).

NOT scheduled yet: periodic invocation arrives with the Phase 6
scheduler (tracked gap). Until then it runs only when called, e.g.
`celery -A worker.main call worker.tasks.maintenance.reclaim_stale_runs`.
"""

import asyncio
from dataclasses import dataclass

import structlog

from worker.core.config import get_worker_settings
from worker.core.dispatch import QUEUE_MAINTENANCE, RECLAIM_TASK_NAME
from worker.core.errors import ErrorCategory
from worker.core.retry import RetryPolicy
from worker.db.engine import worker_engine
from worker.db.reclaim import find_stale_queued, find_stale_running
from worker.db.writes import FinishKind, failure_result
from worker.main import app
from worker.tasks.scrape import (
    Scheduler,
    build_retry_policy,
    finish_and_schedule,
    schedule_scrape,
)

log = structlog.get_logger("worker.tasks.maintenance")


@dataclass(frozen=True)
class SweepResult:
    reclaimed: int = 0
    retries_scheduled: int = 0
    dead_lettered: int = 0
    republished: int = 0


async def sweep(
    *,
    policy: RetryPolicy | None = None,
    schedule: Scheduler | None = None,
    stale_running_seconds: int | None = None,
    stale_queued_grace_seconds: int | None = None,
    database_url: str | None = None,
) -> SweepResult:
    settings = get_worker_settings()
    active_policy = policy if policy is not None else build_retry_policy()
    active_schedule = schedule if schedule is not None else schedule_scrape
    running_after = (
        stale_running_seconds
        if stale_running_seconds is not None
        else settings.stale_running_seconds
    )
    queued_grace = (
        stale_queued_grace_seconds
        if stale_queued_grace_seconds is not None
        else settings.stale_queued_grace_seconds
    )

    reclaimed = retries = dead = republished = 0
    async with worker_engine(database_url) as engine:
        async with engine.connect() as conn:
            stale_running = await find_stale_running(conn, older_than_seconds=running_after)
            stale_queued = await find_stale_queued(conn, grace_seconds=queued_grace)

        for run_id, engine_name in stale_running:
            result = failure_result(
                engine=engine_name,
                category=ErrorCategory.READ_TIMEOUT,
                message="run abandoned (worker lost or timed out)",
                retryable=True,
            )
            try:
                finished = await finish_and_schedule(
                    engine, run_id, result, policy=active_policy, schedule=active_schedule
                )
            except Exception:
                # One bad run must not stop the sweep; its transaction was
                # rolled back, so it is simply retried on the next pass.
                log.exception("scrape_run_reclaim_failed", run_id=str(run_id))
                continue
            if finished.kind is FinishKind.ALREADY_RECORDED:
                continue  # the worker finished it after all
            reclaimed += 1
            if finished.kind is FinishKind.RETRY_SCHEDULED:
                retries += 1
            elif finished.kind is FinishKind.DEAD_LETTERED:
                dead += 1
            log.warning("scrape_run_reclaimed", run_id=str(run_id), outcome=finished.kind.value)

        for run_id in stale_queued:
            try:
                active_schedule(run_id, 0.0)
                republished += 1
            except Exception:
                log.exception("scrape_republish_failed", run_id=str(run_id))

    return SweepResult(reclaimed, retries, dead, republished)


@app.task(name=RECLAIM_TASK_NAME, queue=QUEUE_MAINTENANCE)
def reclaim_stale_runs() -> dict[str, int]:
    result = asyncio.run(sweep())
    return {
        "reclaimed": result.reclaimed,
        "retries_scheduled": result.retries_scheduled,
        "dead_lettered": result.dead_lettered,
        "republished": result.republished,
    }


__all__ = ["SweepResult", "reclaim_stale_runs", "sweep"]
