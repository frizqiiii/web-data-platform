"""Raw capture policy and worker storage settings (Phase 8, ADR-018). No I/O."""

from typing import Any

import pytest
from pydantic import ValidationError
from worker.core.config import WorkerSettings
from worker.processors.capture_policy import (
    StoragePolicy,
    parse_storage_policy,
    resolve_retention_days,
)

_DSNS: dict[str, Any] = {
    "redis_url": "redis://localhost:6379/0",
    "database_url": "postgresql+asyncpg://u:p@localhost:5432/db",
}


def _settings(**overrides: Any) -> WorkerSettings:
    """Keyword values are plain strings (as from an env file); pydantic parses them."""
    return WorkerSettings(**{**_DSNS, **overrides})


@pytest.mark.parametrize(
    ("retain", "succeeded", "expected"),
    [
        ("off", True, False),
        ("off", False, False),
        ("on_failure", True, False),
        ("on_failure", False, True),
        ("always", True, True),
        ("always", False, True),
    ],
)
def test_when_a_document_is_captured(retain: str, succeeded: bool, expected: bool) -> None:
    assert StoragePolicy(retain).wants_capture(succeeded) is expected


@pytest.mark.parametrize(
    "configuration",
    [None, {}, {"storage": None}, {"storage": "always"}, {"storage": {"retain": "weekly"}}],
)
def test_missing_or_malformed_policy_reads_as_off(configuration: dict | None) -> None:
    assert parse_storage_policy(configuration) == StoragePolicy("off", None)


def test_policy_is_read_from_the_configuration() -> None:
    parsed = parse_storage_policy({"storage": {"retain": "always", "retention_days": 14}})
    assert parsed == StoragePolicy("always", 14)


@pytest.mark.parametrize("days", [0, -3, "7", 1.5, None])
def test_unusable_retention_days_fall_back_to_the_default(days: object) -> None:
    parsed = parse_storage_policy({"storage": {"retain": "always", "retention_days": days}})
    assert parsed.retention_days is None


@pytest.mark.parametrize(
    ("policy_days", "expected"),
    [(None, 30), (7, 7), (365, 365), (999, 365)],
)
def test_retention_is_default_then_clamped_to_the_platform_cap(
    policy_days: int | None, expected: int
) -> None:
    policy = StoragePolicy("always", policy_days)
    assert resolve_retention_days(policy, default_days=30, max_days=365) == expected


# --- worker storage settings -------------------------------------------------


def test_storage_is_unconfigured_by_default() -> None:
    settings = _settings()
    assert settings.storage_bucket is None
    assert settings.storage_encryption == "none"
    assert (settings.raw_default_retention_days, settings.raw_max_retention_days) == (30, 365)


def test_empty_strings_from_a_shared_env_file_mean_unset() -> None:
    settings = _settings(storage_endpoint_url="", storage_bucket=" ", storage_access_key_id="")
    assert settings.storage_endpoint_url is None
    assert settings.storage_bucket is None
    assert settings.storage_access_key_id is None


def test_secret_keys_never_appear_in_repr() -> None:
    settings = _settings(
        storage_access_key_id="AKIA-SECRET", storage_secret_access_key="s3cr3t-value"
    )
    assert "AKIA-SECRET" not in repr(settings) and "s3cr3t-value" not in repr(settings)


def test_production_refuses_unencrypted_storage() -> None:
    with pytest.raises(ValidationError, match="sse-s3 or sse-kms"):
        _settings(environment="production", storage_bucket="b", storage_encryption="none")
    ok = _settings(environment="production", storage_bucket="b", storage_encryption="sse-s3")
    assert ok.storage_encryption == "sse-s3"


def test_unencrypted_storage_is_fine_outside_production_and_when_unconfigured() -> None:
    _settings(environment="development", storage_bucket="b")
    _settings(environment="production")


def test_kms_key_requires_kms_mode() -> None:
    with pytest.raises(ValidationError, match="sse-kms"):
        _settings(storage_encryption="sse-s3", storage_kms_key_id="k")


def test_default_retention_cannot_exceed_the_cap() -> None:
    with pytest.raises(ValidationError, match="raw_default_retention_days"):
        _settings(raw_default_retention_days=400, raw_max_retention_days=365)
