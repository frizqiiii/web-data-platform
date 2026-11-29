"""Unit tests for the retry policy and the timing invariants of
WorkerSettings (Phase 5c, ADR-013). No database, no broker."""

import random

import pytest
from pydantic import ValidationError
from worker.core.config import WorkerSettings
from worker.core.dispatch import SCRAPE_HARD_TIME_LIMIT_SECONDS, VISIBILITY_TIMEOUT_SECONDS
from worker.core.retry import (
    RetryPolicy,
    backoff_ceiling,
    compute_backoff_seconds,
    should_retry,
)

_DSNS = {
    "redis_url": "redis://localhost:6379/0",
    "database_url": "postgresql+asyncpg://u:p@localhost:5432/db",
}


@pytest.mark.parametrize(
    ("attempt", "expected"),
    [(1, 30), (2, 60), (3, 120), (4, 240), (5, 300), (6, 300), (50, 300), (10**6, 300)],
)
def test_ceiling_doubles_then_caps(attempt: int, expected: float) -> None:
    assert backoff_ceiling(attempt, base=30, cap=300) == expected


def test_attempt_below_one_is_rejected() -> None:
    with pytest.raises(ValueError, match="failed_attempt"):
        backoff_ceiling(0, base=30, cap=300)


def test_full_jitter_stays_within_zero_and_ceiling_and_actually_varies() -> None:
    rng = random.Random(1234)
    draws = [compute_backoff_seconds(3, base=30, cap=300, rng=rng) for _ in range(2000)]
    assert all(0.0 <= d <= 120.0 for d in draws)
    assert max(draws) - min(draws) > 60  # spread across the range, not a constant
    assert min(draws) < 12 and max(draws) > 108  # reaches both ends of [0, 120]


def test_same_seed_is_reproducible() -> None:
    a = compute_backoff_seconds(2, base=30, cap=300, rng=random.Random(7))
    b = compute_backoff_seconds(2, base=30, cap=300, rng=random.Random(7))
    assert a == b


def test_policy_delay_uses_its_own_parameters() -> None:
    policy = RetryPolicy(base_seconds=1.0, cap_seconds=2.0, rng=random.Random(0))
    assert all(0.0 <= policy.delay_seconds(9) <= 2.0 for _ in range(200))


@pytest.mark.parametrize(
    ("retryable", "attempt", "max_attempts", "expected"),
    [
        (True, 1, 3, True),
        (True, 2, 3, True),
        (True, 3, 3, False),  # budget exhausted
        (True, 1, 1, False),  # a budget of 1 means no retry at all
        (False, 1, 3, False),  # permanent failure never retries
        (False, 3, 3, False),
    ],
)
def test_should_retry(retryable: bool, attempt: int, max_attempts: int, expected: bool) -> None:
    assert (
        should_retry(retryable=retryable, attempt_number=attempt, max_attempts=max_attempts)
        is expected
    )


def test_default_settings_are_valid_and_match_the_approved_numbers() -> None:
    s = WorkerSettings(**_DSNS)  # type: ignore[arg-type]
    assert s.retry_base_backoff_seconds == 30
    assert s.retry_max_backoff_seconds == 300
    assert s.stale_running_seconds == 900
    assert s.stale_queued_grace_seconds == 300
    assert s.retry_max_backoff_seconds < VISIBILITY_TIMEOUT_SECONDS
    assert s.stale_running_seconds > SCRAPE_HARD_TIME_LIMIT_SECONDS


@pytest.mark.parametrize(
    "override",
    [
        {"retry_max_backoff_seconds": VISIBILITY_TIMEOUT_SECONDS},  # would cause redelivery
        {"retry_base_backoff_seconds": 400, "retry_max_backoff_seconds": 300},
        {"stale_running_seconds": SCRAPE_HARD_TIME_LIMIT_SECONDS},  # would fail healthy runs
        {"retry_base_backoff_seconds": 0},
    ],
)
def test_unsafe_timing_settings_fail_fast(override: dict[str, float]) -> None:
    with pytest.raises(ValidationError):
        WorkerSettings(**_DSNS, **override)  # type: ignore[arg-type]
