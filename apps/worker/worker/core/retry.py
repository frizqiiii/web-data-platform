"""Retry policy (Phase 5c, ADR-013). Pure functions, no I/O.

Classification of WHICH failures are retryable stays in
`worker.core.errors` / the engine (`ExecutionError.retryable`); this
module decides WHEN, and whether the attempt budget allows another try.
"""

import random
from dataclasses import dataclass


@dataclass(frozen=True)
class RetryPolicy:
    base_seconds: float
    cap_seconds: float
    rng: random.Random

    @classmethod
    def from_settings(cls) -> "RetryPolicy":
        from worker.core.config import get_worker_settings

        s = get_worker_settings()
        return cls(
            base_seconds=s.retry_base_backoff_seconds,
            cap_seconds=s.retry_max_backoff_seconds,
            rng=random.Random(),
        )

    def delay_seconds(self, failed_attempt: int) -> float:
        return compute_backoff_seconds(
            failed_attempt, base=self.base_seconds, cap=self.cap_seconds, rng=self.rng
        )


def backoff_ceiling(failed_attempt: int, *, base: float, cap: float) -> float:
    """Upper bound of the delay after `failed_attempt` (1-based)."""
    if failed_attempt < 1:
        raise ValueError("failed_attempt must be >= 1")
    # Cap the exponent first so a huge attempt number cannot overflow.
    exponent = min(failed_attempt - 1, 32)
    return float(min(cap, base * (2**exponent)))


def compute_backoff_seconds(
    failed_attempt: int, *, base: float, cap: float, rng: random.Random
) -> float:
    """Full jitter: uniform in [0, min(cap, base * 2**(attempt-1))]."""
    return rng.uniform(0.0, backoff_ceiling(failed_attempt, base=base, cap=cap))


def should_retry(*, retryable: bool, attempt_number: int, max_attempts: int) -> bool:
    """`max_attempts` counts the first try, so with 3 a run may be
    attempted at most 3 times in total."""
    return retryable and attempt_number < max_attempts
