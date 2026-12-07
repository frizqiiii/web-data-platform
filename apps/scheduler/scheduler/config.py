"""Scheduler configuration (Section 58: typed, validated at startup).

A separate Settings class from the API's and the worker's, on purpose
(ADR-002/ADR-015): the processes are deployed and scaled independently.
No defaults for DATABASE_URL / REDIS_URL, so a missing one fails fast.
"""

from functools import lru_cache

from pydantic import Field, PostgresDsn, RedisDsn, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from packages.scheduling.firetime import DEFAULT_ON_TIME_TOLERANCE_SECONDS
from scheduler.heartbeat import DEFAULT_HEARTBEAT_MAX_AGE_SECONDS, DEFAULT_HEARTBEAT_PATH


class SchedulerSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # Same shared-.env reasoning as the API and worker settings.
        extra="ignore",
    )

    redis_url: RedisDsn
    database_url: PostgresDsn
    log_level: str = "INFO"

    # How often the loop looks for due schedules. Must stay well below the
    # on-time tolerance of firetime.decide_due, otherwise normally-late
    # fires would be treated as misfires (validated below).
    poll_interval_seconds: float = Field(5.0, gt=0, le=60)
    # Max schedules dispatched per tick (each in its own transaction).
    batch_size: int = Field(50, ge=1, le=1000)
    # Retry budget snapshotted into jobs.max_attempts; same default as the
    # API's job_default_max_attempts (drift-tested).
    job_default_max_attempts: int = Field(3, ge=1, le=10)
    # How often the ADR-013 sweeper (stale runs / undelivered messages) is
    # triggered. Several scheduler instances each trigger it; the sweeper
    # is idempotent (claim CAS), so duplicates are harmless.
    sweeper_interval_seconds: float = Field(60.0, gt=0)
    # Phase 8 stage 5 (ADR-018): how often the retention / reconciliation tasks
    # are triggered. The first trigger happens shortly after start (see the
    # loop), so a scheduler that restarts more often than the daily scan
    # interval still runs the scan.
    retention_raw_interval_seconds: float = Field(900.0, gt=0)
    retention_versions_interval_seconds: float = Field(3600.0, gt=0)
    reconcile_interval_seconds: float = Field(3600.0, gt=0)
    reconcile_scan_interval_seconds: float = Field(86400.0, gt=0)
    heartbeat_path: str = DEFAULT_HEARTBEAT_PATH
    heartbeat_max_age_seconds: float = Field(DEFAULT_HEARTBEAT_MAX_AGE_SECONDS, gt=0)

    @model_validator(mode="after")
    def _check_timing_invariants(self) -> "SchedulerSettings":
        if self.poll_interval_seconds >= DEFAULT_ON_TIME_TOLERANCE_SECONDS:
            raise ValueError("poll_interval_seconds must be below the on-time tolerance")
        if self.heartbeat_max_age_seconds <= 2 * self.poll_interval_seconds:
            raise ValueError("heartbeat_max_age_seconds must exceed 2 x poll_interval_seconds")
        return self


@lru_cache
def get_scheduler_settings() -> SchedulerSettings:
    return SchedulerSettings()  # type: ignore[call-arg]
