"""Application configuration.

Loaded from environment variables via pydantic-settings. Invalid
configuration must fail fast at startup (Master Prompt Section 58) —
this module deliberately has NO silent defaults for anything
connectivity- or security-relevant (database, redis). Missing them
raises at import/instantiation time, not at first use.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field, PostgresDsn, RedisDsn, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        # "ignore" rather than "forbid": local dev uses ONE shared .env
        # for api/worker/scheduler (e.g. MINIO_* vars), so this process's
        # Settings will legitimately see keys it doesn't declare fields
        # for. Required fields (database_url, redis_url) still fail
        # fast if missing — this only relaxes rejecting *unknown* keys,
        # found necessary by actually running the app (see
        # PHASE_0_REPORT.md), not a blanket loosening of validation.
        extra="ignore",
    )

    environment: Literal["development", "test", "staging", "production"] = "development"
    service_name: str = "web-data-platform-api"

    database_url: PostgresDsn = Field(...)
    database_pool_size: int = 5
    database_max_overflow: int = 10

    redis_url: RedisDsn = Field(...)

    # Phase 5c (ADR-013): total attempts (first try included) snapshotted
    # into jobs.max_attempts at dispatch. Lives here, not in the worker's
    # settings, because the API creates the job and must not import worker.*.
    job_default_max_attempts: int = Field(3, ge=1, le=10)

    log_level: str = "INFO"

    # Phase 8 (ADR-017/018): object storage, read/delete only (the worker writes).
    # All optional: with no bucket the raw-document download/delete endpoints
    # answer 503 and everything else is unaffected.
    storage_provider: str = Field("s3", min_length=1, max_length=32)
    storage_endpoint_url: str | None = None  # empty = AWS S3
    storage_region: str = "us-east-1"
    storage_bucket: str | None = None
    storage_access_key_id: SecretStr | None = None  # empty = boto3 default chain
    storage_secret_access_key: SecretStr | None = None
    storage_force_path_style: bool = False
    storage_encryption: Literal["none", "sse-s3", "sse-kms"] = "none"
    storage_kms_key_id: str | None = None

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

    @model_validator(mode="after")
    def _check_storage(self) -> "Settings":
        # Same rules as the worker's settings (ADR-017).
        if (
            self.environment == "production"
            and self.storage_bucket
            and (self.storage_encryption == "none")
        ):
            raise ValueError("storage_encryption must be sse-s3 or sse-kms in production")
        if self.storage_kms_key_id and self.storage_encryption != "sse-kms":
            raise ValueError("storage_kms_key_id requires storage_encryption=sse-kms")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
