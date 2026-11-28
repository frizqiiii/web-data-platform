"""Worker configuration.

A separate Settings class from the API's (apps/api/app/core/config.py)
on purpose: the API and worker are deployed and scaled independently
(Section 54), and the worker doesn't need database_pool_size etc.
Duplicated fields (redis_url) are intentional isolation, not laziness
— see ADR-002 for the reasoning.
"""

from functools import lru_cache

from pydantic import PostgresDsn, RedisDsn
from pydantic_settings import BaseSettings, SettingsConfigDict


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


@lru_cache
def get_worker_settings() -> WorkerSettings:
    return WorkerSettings()  # type: ignore[call-arg]
