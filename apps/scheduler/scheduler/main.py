"""Scheduler process entrypoint (Phase 6, ADR-015).

`python -m scheduler.main` runs the loop until SIGTERM/SIGINT. Several
instances may run at once: duplicate dispatch is prevented by row locking
and deterministic idempotency keys (scheduler/dispatch.py), not by leader
election, so any instance can crash or restart at any time.
"""

import asyncio
import signal

import structlog

from scheduler.config import SchedulerSettings, get_scheduler_settings
from scheduler.db.engine import create_scheduler_engine
from scheduler.dispatch import TickResult, run_due_schedules
from scheduler.heartbeat import write_heartbeat
from scheduler.logging import configure_logging
from scheduler.loop import SchedulerLoop
from scheduler.periodic import build_periodic_tasks
from scheduler.publisher import CelerySender, TaskSender

log = structlog.get_logger("scheduler.main")


async def run_forever(
    settings: SchedulerSettings,
    *,
    sender: TaskSender | None = None,
    stop: asyncio.Event | None = None,
) -> None:
    engine = create_scheduler_engine(str(settings.database_url))
    active_sender = sender if sender is not None else CelerySender(str(settings.redis_url))
    stop_event = stop if stop is not None else asyncio.Event()

    async def tick() -> TickResult:
        return await run_due_schedules(
            engine,
            max_attempts=settings.job_default_max_attempts,
            batch_size=settings.batch_size,
        )

    loop = SchedulerLoop(
        tick=tick,
        sender=active_sender,
        poll_interval_seconds=settings.poll_interval_seconds,
        sweeper_interval_seconds=settings.sweeper_interval_seconds,
        heartbeat=lambda: write_heartbeat(settings.heartbeat_path),
        periodic=build_periodic_tasks(settings),
    )

    running = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        running.add_signal_handler(sig, stop_event.set)

    log.info(
        "scheduler_started",
        poll_interval_seconds=settings.poll_interval_seconds,
        batch_size=settings.batch_size,
        sweeper_interval_seconds=settings.sweeper_interval_seconds,
    )
    try:
        await loop.run(stop_event)
    finally:
        await engine.dispose()
        log.info("scheduler_stopped")


def main() -> None:
    settings = get_scheduler_settings()
    configure_logging(settings.log_level)
    asyncio.run(run_forever(settings))


if __name__ == "__main__":
    main()
