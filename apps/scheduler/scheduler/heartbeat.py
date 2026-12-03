"""Liveness heartbeat for the scheduler process (Docker HEALTHCHECK).

The loop writes the current epoch time to a file after every tick that
reached the database successfully. `scheduler.healthcheck` reports the
process healthy only while that timestamp is fresh, so a hung loop, a lost
database or a crash-looping tick turns the container unhealthy. No open
port is needed. The write is atomic (temp file + rename).
"""

import os
import time
from pathlib import Path

DEFAULT_HEARTBEAT_PATH = "/tmp/scheduler-heartbeat"  # noqa: S108 - container-local file
DEFAULT_HEARTBEAT_MAX_AGE_SECONDS = 30.0


def write_heartbeat(path: str, *, now: float | None = None) -> None:
    stamp = time.time() if now is None else now
    tmp = f"{path}.tmp"
    Path(tmp).write_text(f"{stamp}\n")
    os.replace(tmp, path)


def heartbeat_age(path: str, *, now: float | None = None) -> float | None:
    """Seconds since the last heartbeat, or None if missing/unreadable."""
    try:
        stamp = float(Path(path).read_text().strip())
    except (OSError, ValueError):
        return None
    current = time.time() if now is None else now
    return max(0.0, current - stamp)


def is_healthy(path: str, max_age_seconds: float, *, now: float | None = None) -> bool:
    age = heartbeat_age(path, now=now)
    return age is not None and age <= max_age_seconds
