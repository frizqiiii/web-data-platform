"""Worker configuration.

A separate Settings class from the API's (apps/api/app/core/config.py)
on purpose: the API and worker are deployed and scaled independently
(Section 54), and the worker doesn't need database_pool_size etc.
Duplicated fields (redis_url) are intentional isolation, not laziness
— see ADR-002 for the reasoning.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field, PostgresDsn, RedisDsn, SecretStr, field_validator, model_validator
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
    environment: Literal["development", "test", "staging", "production"] = "development"

    # Phase 8 (ADR-017/018): object storage for raw documents. All optional:
    # a scraper that does not opt in to capture never touches storage. With
    # no bucket configured, a scraper that DOES opt in fails its run with a
    # clear VALIDATION_ERROR instead of silently dropping the document.
    storage_provider: str = Field("s3", min_length=1, max_length=32)  # label stored per document
    storage_endpoint_url: str | None = None  # empty = AWS S3
    storage_region: str = "us-east-1"
    storage_bucket: str | None = None
    storage_access_key_id: SecretStr | None = None  # empty = boto3 default chain (IAM role)
    storage_secret_access_key: SecretStr | None = None
    storage_force_path_style: bool = False
    storage_encryption: Literal["none", "sse-s3", "sse-kms"] = "none"
    storage_kms_key_id: str | None = None
    # Retention for a scraper that sets none; and the hard cap no scraper can exceed.
    raw_default_retention_days: int = Field(30, ge=1)
    raw_max_retention_days: int = Field(365, ge=1)
    # Phase 8 stage 5 (ADR-018): retention and reconciliation. A raw delete that
    # failed this many times stays DELETING (logged every pass, never retried
    # automatically again) until an operator looks at it.
    raw_sweep_batch_size: int = Field(100, ge=1, le=1000)
    raw_delete_max_attempts: int = Field(5, ge=1, le=100)
    # Record versions: rows deleted per transaction, and transactions per dataset per pass.
    version_sweep_batch_size: int = Field(500, ge=1, le=5000)
    version_sweep_max_batches: int = Field(10, ge=1, le=1000)
    # A PENDING raw document is only cleaned up after this long. Must exceed
    # stale_running_seconds so a run that is still being reclaimed is never touched.
    raw_pending_grace_seconds: int = Field(3600, gt=0)
    # Upper bound on objects looked at by one daily orphan scan.
    reconcile_scan_max_keys: int = Field(100_000, ge=1000)

    @field_validator(
        "storage_endpoint_url",
        "storage_bucket",
        "storage_access_key_id",
        "storage_secret_access_key",
        "storage_kms_key_id",
        mode="before",
    )
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        # A shared .env often carries `STORAGE_ENDPOINT_URL=` for "use AWS".
        return None if isinstance(value, str) and not value.strip() else value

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
        if self.raw_pending_grace_seconds <= self.stale_running_seconds:
            raise ValueError("raw_pending_grace_seconds must exceed stale_running_seconds")
        if self.raw_default_retention_days > self.raw_max_retention_days:
            raise ValueError("raw_default_retention_days must not exceed raw_max_retention_days")
        # ADR-017: production must request provider-side encryption.
        if (
            self.environment == "production"
            and self.storage_bucket
            and self.storage_encryption == "none"
        ):
            raise ValueError("storage_encryption must be sse-s3 or sse-kms in production")
        if self.storage_kms_key_id and self.storage_encryption != "sse-kms":
            raise ValueError("storage_kms_key_id requires storage_encryption=sse-kms")
        return self


@lru_cache
def get_worker_settings() -> WorkerSettings:
    return WorkerSettings()  # type: ignore[call-arg]
