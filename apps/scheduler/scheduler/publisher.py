"""Publishes dispatched runs to the broker (ADR-012, ADR-015).

Same contract as apps/api/app/services/job_publisher.py: a Celery CLIENT
sends the scrape task by NAME onto a queue NAME with the run id as the
only argument (§26). Publishing happens AFTER the dispatch transaction
commits; a broker failure never raises: failed ids are returned and the
runs stay QUEUED for the ADR-013 sweeper to republish.

The constants duplicate worker/core/dispatch.py and are drift-tested in
apps/api/tests/unit/test_scheduler_db_drift.py.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

import structlog

SCRAPE_TARGET_TASK_NAME = "worker.tasks.scrape.scrape_target"
QUEUE_SCRAPE_DEFAULT = "scrape.default"

log = structlog.get_logger("scheduler.publisher")


class TaskSender(Protocol):
    def send_task(self, name: str, args: list[Any], queue: str) -> Any: ...


@dataclass(frozen=True)
class PublishResult:
    published: list[uuid.UUID] = field(default_factory=list)
    failed: list[uuid.UUID] = field(default_factory=list)


class CelerySender:
    """Lazily-built Celery client so importing this module never opens a
    broker connection."""

    def __init__(self, broker_url: str) -> None:
        self._broker_url = broker_url
        self._app: Any = None

    def send_task(self, name: str, args: list[Any], queue: str) -> Any:
        if self._app is None:
            from celery import Celery

            self._app = Celery(
                "web_data_platform_scheduler_publisher",
                broker=self._broker_url,
                broker_connection_retry_on_startup=False,
            )
            self._app.conf.update(task_serializer="json", accept_content=["json"])
        return self._app.send_task(name, args=args, queue=queue)


def publish_runs(run_ids: Iterable[uuid.UUID], *, sender: TaskSender) -> PublishResult:
    published: list[uuid.UUID] = []
    failed: list[uuid.UUID] = []
    for run_id in run_ids:
        try:
            sender.send_task(SCRAPE_TARGET_TASK_NAME, [str(run_id)], QUEUE_SCRAPE_DEFAULT)
        except Exception as exc:
            log.error("scheduler_publish_failed", run_id=str(run_id), error_type=type(exc).__name__)
            failed.append(run_id)
        else:
            published.append(run_id)
    return PublishResult(published=published, failed=failed)
