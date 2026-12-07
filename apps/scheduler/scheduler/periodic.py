"""Periodic maintenance triggers (Phase 8 stage 5, ADR-018).

The scheduler sends these worker tasks by NAME to the maintenance queue,
exactly like the ADR-013 sweeper. The tasks are idempotent, so several
scheduler instances triggering the same task is harmless.

The names duplicate worker/core/dispatch.py; drift-tested in
apps/api/tests/unit/test_scheduler_db_drift.py.
"""

from dataclasses import dataclass

from scheduler.config import SchedulerSettings

RETENTION_RAW_TASK_NAME = "worker.tasks.retention.retention_sweep_raw"
RETENTION_VERSIONS_TASK_NAME = "worker.tasks.retention.retention_sweep_versions"
STORAGE_RECONCILE_TASK_NAME = "worker.tasks.retention.storage_reconcile"
QUEUE_MAINTENANCE = "maintenance"


@dataclass(frozen=True)
class PeriodicTask:
    name: str  # label for logs
    task_name: str
    interval_seconds: float
    args: tuple[object, ...] = ()
    queue: str = QUEUE_MAINTENANCE


def build_periodic_tasks(settings: SchedulerSettings) -> list[PeriodicTask]:
    return [
        PeriodicTask(
            "retention_raw", RETENTION_RAW_TASK_NAME, settings.retention_raw_interval_seconds
        ),
        PeriodicTask(
            "retention_versions",
            RETENTION_VERSIONS_TASK_NAME,
            settings.retention_versions_interval_seconds,
        ),
        PeriodicTask("reconcile", STORAGE_RECONCILE_TASK_NAME, settings.reconcile_interval_seconds),
        PeriodicTask(
            "reconcile_scan",
            STORAGE_RECONCILE_TASK_NAME,
            settings.reconcile_scan_interval_seconds,
            args=(True,),
        ),
    ]
