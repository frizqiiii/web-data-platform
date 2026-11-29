"""Finding abandoned work (Phase 5c, ADR-013). Read-only queries.

* stale RUNNING: a worker was killed (or lost) mid-run, so the row never
  left RUNNING and a redelivered message is skipped by the claim CAS.
* stale QUEUED: the row was committed but its message never reached a
  worker (broker down at publish time, message lost).

Acting on them is `worker.tasks.maintenance.sweep`. Nothing here changes
state, so concurrent sweepers are safe: the state changes that follow
are compare-and-set.
"""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from worker.db.tables import RUN_STATUS_QUEUED, RUN_STATUS_RUNNING, scrape_runs


async def find_stale_running(
    conn: AsyncConnection, *, older_than_seconds: int, limit: int = 100, now: datetime | None = None
) -> list[tuple[uuid.UUID, str]]:
    """(run_id, engine) of RUNNING runs claimed more than
    `older_than_seconds` ago."""
    cutoff = (now or datetime.now(UTC)) - timedelta(seconds=older_than_seconds)
    rows = await conn.execute(
        select(scrape_runs.c.id, scrape_runs.c.engine)
        .where(scrape_runs.c.status == RUN_STATUS_RUNNING, scrape_runs.c.started_at < cutoff)
        .order_by(scrape_runs.c.started_at)
        .limit(limit)
    )
    return [(r.id, r.engine) for r in rows]


async def find_stale_queued(
    conn: AsyncConnection, *, grace_seconds: int, limit: int = 100, now: datetime | None = None
) -> list[uuid.UUID]:
    """QUEUED runs whose start time (not_before for retries, else
    created_at) is more than `grace_seconds` in the past."""
    cutoff = (now or datetime.now(UTC)) - timedelta(seconds=grace_seconds)
    rows = await conn.execute(
        select(scrape_runs.c.id)
        .where(
            scrape_runs.c.status == RUN_STATUS_QUEUED,
            func.coalesce(scrape_runs.c.not_before, scrape_runs.c.created_at) < cutoff,
        )
        .order_by(func.coalesce(scrape_runs.c.not_before, scrape_runs.c.created_at))
        .limit(limit)
    )
    return [r.id for r in rows]
