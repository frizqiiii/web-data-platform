"""Cleanup of the rows the scheduler integration tests create.

The tests share one PostgreSQL database with the rest of the suite. Runs they
leave QUEUED (the scheduler creates them, nothing executes them) become
"stale" after the sweeper's grace period and, because the sweeper looks at the
oldest 100 stale runs, would crowd out the data of the worker sweep tests on a
long-lived development database. Deleting the test organizations cascades to
their projects, scrapers, targets, schedules, jobs, runs and dead letters.
Users are left in place (they are harmless).
"""

import pytest_asyncio
from sqlalchemy import text

_DELETE_TEST_ORGS = text(
    "DELETE FROM organizations WHERE slug LIKE 'sched-%' OR slug LIKE 'equiv-%'"
)


async def _cleanup() -> None:
    from app.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        await db.execute(_DELETE_TEST_ORGS)
        await db.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def cleanup_scheduler_test_data():  # type: ignore[no-untyped-def]
    await _cleanup()  # also heals leftovers from earlier runs
    yield
    await _cleanup()
