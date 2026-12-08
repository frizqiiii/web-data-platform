"""Queue and task-dispatch constants (Phase 5b, ADR-012).

Queue names are Master Prompt §26. The API publishes by task NAME onto
a queue NAME and must not import `worker.*` (ADR-008), so
`apps/api/app/services/job_publisher.py` duplicates the values it
needs; `apps/api/tests/unit/test_dispatch_constants_drift.py` fails if
the two copies diverge.
"""

QUEUE_SCRAPE_HIGH = "scrape.high"
QUEUE_SCRAPE_DEFAULT = "scrape.default"
QUEUE_SCRAPE_LOW = "scrape.low"
QUEUE_PROCESS_DEFAULT = "process.default"
QUEUE_NOTIFICATIONS = "notifications"
QUEUE_MAINTENANCE = "maintenance"

ALL_QUEUES: tuple[str, ...] = (
    QUEUE_SCRAPE_HIGH,
    QUEUE_SCRAPE_DEFAULT,
    QUEUE_SCRAPE_LOW,
    QUEUE_PROCESS_DEFAULT,
    QUEUE_NOTIFICATIONS,
    QUEUE_MAINTENANCE,
)

SCRAPE_TARGET_TASK_NAME = "worker.tasks.scrape.scrape_target"
PING_TASK_NAME = "worker.tasks.ping.ping"
RECLAIM_TASK_NAME = "worker.tasks.maintenance.reclaim_stale_runs"
# Phase 8 stage 5 (ADR-018): triggered periodically by the scheduler.
RETENTION_RAW_TASK_NAME = "worker.tasks.retention.retention_sweep_raw"
RETENTION_VERSIONS_TASK_NAME = "worker.tasks.retention.retention_sweep_versions"
STORAGE_RECONCILE_TASK_NAME = "worker.tasks.retention.storage_reconcile"
# Stage 6: manual trigger only (no scheduler, no API).
REPLAY_TASK_NAME = "worker.tasks.replay.replay_raw_document"

# Per-task time limits. The largest per-run timeout the API accepts is
# 300 s (scraper_configuration `timeout_seconds` max); the soft limit
# leaves headroom for DNS/TLS/connect and the result write, and the hard
# limit leaves time for the soft-limit handler to record its outcome.
SCRAPE_SOFT_TIME_LIMIT_SECONDS = 330
SCRAPE_HARD_TIME_LIMIT_SECONDS = 360

# Redis transport: an unacked message is redelivered after this many
# seconds. With acks_late a hard-killed worker's message returns to the
# queue after the timeout. It MUST stay above the hard time limit (and,
# from 5c, above the largest retry backoff) or a still-running task
# would be delivered twice. A unit test enforces the first relation.
VISIBILITY_TIMEOUT_SECONDS = 3600
