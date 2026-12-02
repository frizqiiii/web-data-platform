"""Async database engine for the scheduler process (ADR-015 D2).

Unlike the worker (one engine per short task, NullPool), the scheduler is
one long-lived process running a single event loop, so a small pool is
safe and avoids reconnecting on every tick.
"""

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine


def create_scheduler_engine(database_url: str, *, pool_size: int = 3) -> AsyncEngine:
    return create_async_engine(database_url, pool_size=pool_size, pool_pre_ping=True)
