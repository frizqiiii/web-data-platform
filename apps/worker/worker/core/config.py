"""Worker configuration.

A separate Settings class from the API's (apps/api/app/core/config.py)
on purpose: the API and worker are deployed and scaled independently
(Section 54), and the worker doesn't need database_pool_size etc.
Duplicated fields (redis_url) are intentional isolation, not laziness
— see ADR-002 for the reasoning.
"""

from functools import lru_cache

from pydantic import Field, PostgresDsn, RedisDsn, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from worker.core.dispatch import SCRAPE_HARD_TIME_LIMIT_SECONDS, VISIBILITY_TIMEOUT_SECONDS


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # See apps/api/app/core/config.py for why this is "ignore" not
        # "forbid" — same shared-.env reasoning applies here.
        extra="ignore",
    )

    redis_url: RedisDsn
    # Phase 5a (ADR-011): the worker has its own database access. No
    # default on purpose — a missing DATABASE_URL must fail fast at
    # startup (Section 58), same as the API's Settings.
    database_url: PostgresDsn
    log_level: str = "INFO"

    # Phase 5c (ADR-013). Retry delay before attempt n+1 is
    # uniform(0, min(cap, base * 2**(n-1))) seconds ("full jitter").
    retry_base_backoff_seconds: float = Field(30.0, gt=0)
    retry_max_backoff_seconds: float = Field(300.0, gt=0)
    # A RUNNING run older than this is presumed abandoned (worker lost).
    stale_running_seconds: int = Field(900, gt=0)
    # A QUEUED run this long past its start time was likely never delivered.
    stale_queued_grace_seconds: int = Field(300, gt=0)

    @model_validator(mode="after")
    def _check_timing_invariants(self) -> "WorkerSettings":
        # A backoff at or above the Redis visibility timeout would make
        # the broker redeliver an ETA task that is merely waiting.
        if self.retry_max_backoff_seconds >= VISIBILITY_TIMEOUT_SECONDS:
            raise ValueError("retry_max_backoff_seconds must be below the visibility timeout")
        if self.retry_base_backoff_seconds > self.retry_max_backoff_seconds:
            raise ValueError("retry_base_backoff_seconds must not exceed the cap")
        # A run legitimately takes up to the hard time limit; reclaiming
        # earlier would fail healthy runs.
        if self.stale_running_seconds <= SCRAPE_HARD_TIME_LIMIT_SECONDS:
            raise ValueError("stale_running_seconds must exceed the task hard time limit")
        return self


@lru_cache
def get_worker_settings() -> WorkerSettings:
    return WorkerSettings()  # type: ignore[call-arg]
