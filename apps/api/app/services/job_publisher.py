"""Publishes dispatched runs to the broker (Phase 5b, ADR-012).

The API is a Celery CLIENT only: it sends a task by NAME onto a queue
NAME with the run id as the sole argument (§26: IDs, not payloads). It
never imports `worker.*` (ADR-008). The constants below duplicate
worker/core/dispatch.py and are drift-tested
(tests/unit/test_dispatch_constants_drift.py).

Publishing happens AFTER the dispatch transaction commits. If the
broker is down the runs simply stay QUEUED in the database; nothing is
lost, but nothing runs until they are re-published. A sweeper that
re-publishes stale QUEUED runs is deferred to 5c/Phase 6 (tracked gap).
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

import structlog

SCRAPE_TARGET_TASK_NAME = "worker.tasks.scrape.scrape_target"
QUEUE_SCRAPE_DEFAULT = "scrape.default"

log = structlog.get_logger("app.job_publisher")


class TaskSender(Protocol):
    def send_task(self, name: str, args: list[Any], queue: str) -> Any: ...


@dataclass(frozen=True)
class PublishResult:
    published: list[uuid.UUID] = field(default_factory=list)
    failed: list[uuid.UUID] = field(default_factory=list)


class _CelerySender:
    """Lazily-built Celery client so importing this module never opens a
    broker connection."""

    def __init__(self) -> None:
        self._app: Any = None

    def send_task(self, name: str, args: list[Any], queue: str) -> Any:
        if self._app is None:
            from celery import Celery

            from app.core.config import get_settings

            self._app = Celery(
                "web_data_platform_api_publisher",
                broker=str(get_settings().redis_url),
                broker_connection_retry_on_startup=False,
            )
            self._app.conf.update(task_serializer="json", accept_content=["json"])
        return self._app.send_task(name, args=args, queue=queue)


_default_sender = _CelerySender()


def get_default_sender() -> TaskSender:
    return _default_sender


def publish_runs(
    run_ids: Iterable[uuid.UUID], *, sender: TaskSender | None = None
) -> PublishResult:
    """Send one scrape task per run id. Never raises for a broker
    failure: failed ids are returned (and logged) so the caller can
    still answer the request; the runs remain QUEUED."""
    active = sender if sender is not None else _default_sender
    published: list[uuid.UUID] = []
    failed: list[uuid.UUID] = []
    for run_id in run_ids:
        try:
            active.send_task(SCRAPE_TARGET_TASK_NAME, [str(run_id)], QUEUE_SCRAPE_DEFAULT)
        except Exception as exc:
            log.error("job_publish_failed", run_id=str(run_id), error_type=type(exc).__name__)
            failed.append(run_id)
        else:
            published.append(run_id)
    return PublishResult(published=published, failed=failed)
