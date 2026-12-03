"""Docker HEALTHCHECK entrypoint: `python -m scheduler.healthcheck`.

Exit 0 when the heartbeat is fresh, 1 otherwise. Reads only two optional
environment variables, so it works without the database/redis settings.
"""

import os
import sys

from scheduler.heartbeat import (
    DEFAULT_HEARTBEAT_MAX_AGE_SECONDS,
    DEFAULT_HEARTBEAT_PATH,
    heartbeat_age,
    is_healthy,
)


def main() -> int:
    path = os.environ.get("HEARTBEAT_PATH", DEFAULT_HEARTBEAT_PATH)
    try:
        max_age = float(
            os.environ.get("HEARTBEAT_MAX_AGE_SECONDS", DEFAULT_HEARTBEAT_MAX_AGE_SECONDS)
        )
    except ValueError:
        max_age = DEFAULT_HEARTBEAT_MAX_AGE_SECONDS
    if is_healthy(path, max_age):
        return 0
    age = heartbeat_age(path)
    detail = "missing" if age is None else f"{age:.0f}s old"
    print(f"scheduler unhealthy: heartbeat {detail} (max {max_age:.0f}s)", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
