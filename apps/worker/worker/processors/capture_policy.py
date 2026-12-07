"""Raw capture policy (Phase 8, ADR-018 D4): pure, no I/O.

    retain = off         never (the default)
    retain = on_failure  only when the run ends FAILED (a 5xx page, or a
                         document the pipeline could not process)
    retain = always      whenever the engine retained a body

Kept apart from `capture.py` so it can be tested without a database.
"""

from dataclasses import dataclass
from typing import Any

RETAIN_OFF = "off"
RETAIN_ON_FAILURE = "on_failure"
RETAIN_ALWAYS = "always"
_RETAIN_VALUES = frozenset({RETAIN_OFF, RETAIN_ON_FAILURE, RETAIN_ALWAYS})


@dataclass(frozen=True)
class StoragePolicy:
    retain: str = RETAIN_OFF
    retention_days: int | None = None

    def wants_capture(self, run_succeeded: bool) -> bool:
        if self.retain == RETAIN_ALWAYS:
            return True
        return self.retain == RETAIN_ON_FAILURE and not run_succeeded


def parse_storage_policy(configuration: dict[str, Any] | None) -> StoragePolicy:
    """Defensive: the API validated this at write time; anything unexpected
    reads as `off` (never as an error that could fail healthy runs)."""
    raw = (configuration or {}).get("storage")
    if not isinstance(raw, dict):
        return StoragePolicy()
    retain = raw.get("retain", RETAIN_OFF)
    if retain not in _RETAIN_VALUES:
        return StoragePolicy()
    days = raw.get("retention_days")
    return StoragePolicy(retain, days if type(days) is int and days >= 1 else None)


def resolve_retention_days(policy: StoragePolicy, *, default_days: int, max_days: int) -> int:
    """Per-scraper value, else the platform default, never above the platform cap."""
    return min(policy.retention_days or default_days, max_days)
