"""Celery application entrypoint.

Phase 0 proved the worker can reach Redis (worker.tasks.ping). Phase 5b
adds the real scrape task (worker.tasks.scrape) and §26 queue routing;
see ADR-012.
"""

from celery import Celery
from kombu import Queue

from worker.core.config import get_worker_settings
from worker.core.dispatch import (
    ALL_QUEUES,
    PING_TASK_NAME,
    QUEUE_MAINTENANCE,
    QUEUE_SCRAPE_DEFAULT,
    RECLAIM_TASK_NAME,
    REPLAY_TASK_NAME,
    RETENTION_RAW_TASK_NAME,
    RETENTION_VERSIONS_TASK_NAME,
    SCRAPE_TARGET_TASK_NAME,
    STORAGE_RECONCILE_TASK_NAME,
    VISIBILITY_TIMEOUT_SECONDS,
)

settings = get_worker_settings()

app = Celery(
    "web_data_platform_worker",
    broker=str(settings.redis_url),
    backend=str(settings.redis_url),
    include=[
        "worker.tasks.ping",
        "worker.tasks.scrape",
        "worker.tasks.maintenance",
        "worker.tasks.retention",
        "worker.tasks.replay",
    ],
)

app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    # Section 26 queues. Declared explicitly because a worker only
    # consumes queues it knows about.
    task_queues=[Queue(name) for name in ALL_QUEUES],
    task_default_queue=QUEUE_MAINTENANCE,
    task_routes={
        SCRAPE_TARGET_TASK_NAME: {"queue": QUEUE_SCRAPE_DEFAULT},
        PING_TASK_NAME: {"queue": QUEUE_MAINTENANCE},
        RECLAIM_TASK_NAME: {"queue": QUEUE_MAINTENANCE},
        RETENTION_RAW_TASK_NAME: {"queue": QUEUE_MAINTENANCE},
        RETENTION_VERSIONS_TASK_NAME: {"queue": QUEUE_MAINTENANCE},
        STORAGE_RECONCILE_TASK_NAME: {"queue": QUEUE_MAINTENANCE},
        REPLAY_TASK_NAME: {"queue": QUEUE_MAINTENANCE},
    },
    # ADR-012: acknowledge AFTER the task finishes so a crashed worker's
    # message is redelivered; the DB compare-and-set claim makes the
    # redelivery harmless. Prefetch 1 so one slow scrape does not hold
    # unrelated messages reserved.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_transport_options={"visibility_timeout": VISIBILITY_TIMEOUT_SECONDS},
)
