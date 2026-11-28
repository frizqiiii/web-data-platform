"""Async database engine for worker tasks.

Celery tasks are synchronous; the engine pipeline is async. Each task
therefore runs one `asyncio.run(...)` and opens its OWN engine inside
it (ADR-011, decision D2). `NullPool` is deliberate: an asyncpg
connection is bound to the event loop that created it, and a prefork
Celery child must not inherit pooled connections from its parent, so
no connection may outlive the task's event loop. The cost is one
connection setup per task, which is small next to a network fetch.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from worker.core.config import get_worker_settings


def create_worker_engine(database_url: str | None = None) -> AsyncEngine:
    url = database_url if database_url is not None else str(get_worker_settings().database_url)
    return create_async_engine(url, poolclass=NullPool)


@asynccontextmanager
async def worker_engine(database_url: str | None = None) -> AsyncIterator[AsyncEngine]:
    """Create an engine for the duration of one task and always
    dispose it, so no connection leaks past the event loop."""
    engine = create_worker_engine(database_url)
    try:
        yield engine
    finally:
        await engine.dispose()
