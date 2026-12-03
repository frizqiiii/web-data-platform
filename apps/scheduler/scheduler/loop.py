"""The scheduler loop: tick, publish, heartbeat, trigger the sweeper.

Everything time- or I/O-related is injected so the loop is unit-testable
without a database or broker. Behaviour (ADR-015):

* A failing tick is logged and the loop continues; the heartbeat is NOT
  refreshed, so a persistent failure turns the container unhealthy.
* Run ids are published AFTER the dispatch transactions committed
  (ADR-012). A broker failure never raises: the runs stay QUEUED and the
  sweeper republishes them.
* The ADR-013 sweeper is triggered every `sweeper_interval_seconds` via a
  Celery task on the maintenance queue.
* On stop, the current iteration finishes (each dispatch transaction is
  short) and the loop returns.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable

import structlog

from scheduler.dispatch import TickResult
from scheduler.publisher import TaskSender, publish_runs

log = structlog.get_logger("scheduler.loop")

# Duplicated from worker/core/dispatch.py; drift-tested in
# apps/api/tests/unit/test_scheduler_db_drift.py.
RECLAIM_TASK_NAME = "worker.tasks.maintenance.reclaim_stale_runs"
QUEUE_MAINTENANCE = "maintenance"


class SchedulerLoop:
    def __init__(
        self,
        *,
        tick: Callable[[], Awaitable[TickResult]],
        sender: TaskSender,
        poll_interval_seconds: float,
        sweeper_interval_seconds: float,
        heartbeat: Callable[[], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._tick = tick
        self._sender = sender
        self._poll = poll_interval_seconds
        self._sweeper_interval = sweeper_interval_seconds
        self._heartbeat = heartbeat
        self._clock = clock
        self._next_sweep = clock() + sweeper_interval_seconds

    async def run_once(self) -> bool:
        """One tick + publish + heartbeat. Returns False if the tick failed."""
        try:
            result = await self._tick()
        except Exception:
            log.exception("scheduler_tick_failed")
            return False

        if result.run_ids:
            published = await asyncio.to_thread(publish_runs, result.run_ids, sender=self._sender)
            if published.failed:
                log.warning(
                    "scheduler_publish_incomplete",
                    failed=len(published.failed),
                    published=len(published.published),
                )
        log.info(
            "scheduler_tick",
            dispatched=len(result.dispatched),
            outcomes=len(result.outcomes),
        )
        try:
            self._heartbeat()
        except OSError:
            log.exception("scheduler_heartbeat_failed")
        return True

    async def maybe_sweep(self) -> bool:
        """Trigger the sweeper if its interval elapsed. True if triggered."""
        if self._clock() < self._next_sweep:
            return False
        self._next_sweep = self._clock() + self._sweeper_interval
        try:
            await asyncio.to_thread(
                self._sender.send_task, RECLAIM_TASK_NAME, [], QUEUE_MAINTENANCE
            )
        except Exception as exc:
            log.error("scheduler_sweeper_trigger_failed", error_type=type(exc).__name__)
            return False
        log.info("scheduler_sweeper_triggered")
        return True

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.run_once()
            await self.maybe_sweep()
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._poll)
            except TimeoutError:
                continue
