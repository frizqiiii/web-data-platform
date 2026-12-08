"""Drift guards for Phase 5b duplicated constants (ADR-008/011/012).

The API must not import `worker.*` in production code; this is the one
place both copies are compared. Also pins the Celery configuration that
the retry/idempotency design depends on."""

import uuid

import pytest
from app.core.config import Settings
from app.models.dead_letter import MAX_TRACEBACK_LENGTH as API_MAX_TRACEBACK
from app.models.job import JobStatus
from app.models.scrape_run import MAX_ERROR_MESSAGE_LENGTH as API_MAX_ERROR
from app.models.scrape_run import MAX_URL_LENGTH as API_MAX_URL
from app.models.scrape_run import ScrapeRunStatus
from app.services import execution_history_service as api_svc
from app.services import job_publisher
from app.services.job_publisher import PublishResult, publish_runs
from worker.core import dispatch as worker_dispatch
from worker.db import tables as wt
from worker.db import writes as ww
from worker.main import app as celery_app


def test_task_name_and_default_queue_match() -> None:
    assert job_publisher.SCRAPE_TARGET_TASK_NAME == worker_dispatch.SCRAPE_TARGET_TASK_NAME
    assert job_publisher.QUEUE_SCRAPE_DEFAULT == worker_dispatch.QUEUE_SCRAPE_DEFAULT
    assert job_publisher.QUEUE_SCRAPE_DEFAULT in worker_dispatch.ALL_QUEUES


def test_all_section_26_queues_declared_and_scrape_routed() -> None:
    declared = {q.name for q in celery_app.conf.task_queues}
    assert declared == set(worker_dispatch.ALL_QUEUES)
    routes = celery_app.conf.task_routes
    assert routes[worker_dispatch.SCRAPE_TARGET_TASK_NAME]["queue"] == "scrape.default"


def test_scrape_task_is_registered_under_the_published_name() -> None:
    celery_app.loader.import_default_modules()
    assert job_publisher.SCRAPE_TARGET_TASK_NAME in celery_app.tasks


def test_acks_late_and_single_prefetch() -> None:
    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.task_reject_on_worker_lost is True
    assert celery_app.conf.worker_prefetch_multiplier == 1


def test_visibility_timeout_exceeds_hard_time_limit() -> None:
    vt = celery_app.conf.broker_transport_options["visibility_timeout"]
    assert vt > worker_dispatch.SCRAPE_HARD_TIME_LIMIT_SECONDS
    assert (
        worker_dispatch.SCRAPE_SOFT_TIME_LIMIT_SECONDS
        < worker_dispatch.SCRAPE_HARD_TIME_LIMIT_SECONDS
    )


def test_status_literals_match_api_enums() -> None:
    assert JobStatus.QUEUED.value == wt.JOB_STATUS_QUEUED
    assert JobStatus.RUNNING.value == wt.JOB_STATUS_RUNNING
    assert JobStatus.SUCCEEDED.value == wt.JOB_STATUS_SUCCEEDED
    assert JobStatus.FAILED.value == wt.JOB_STATUS_FAILED
    assert ScrapeRunStatus.QUEUED.value == wt.RUN_STATUS_QUEUED
    assert ScrapeRunStatus.RUNNING.value == wt.RUN_STATUS_RUNNING
    assert ScrapeRunStatus.SUCCEEDED.value == wt.RUN_STATUS_SUCCEEDED
    assert ScrapeRunStatus.FAILED.value == wt.RUN_STATUS_FAILED


def test_worker_write_constants_match_api_service() -> None:
    assert ww.SAFE_RESPONSE_HEADER_NAMES == api_svc.SAFE_RESPONSE_HEADER_NAMES
    assert ww.MAX_HEADER_VALUE_LENGTH == api_svc.MAX_HEADER_VALUE_LENGTH
    assert ww.MAX_URL_LENGTH == API_MAX_URL
    assert ww.MAX_ERROR_MESSAGE_LENGTH == API_MAX_ERROR


def test_worker_sanitize_headers_matches_api() -> None:
    headers = {"Content-Type": "a", "Set-Cookie": "x", "ETag": "e" * 900, "Authorization": "t"}
    assert ww.sanitize_headers(headers) == api_svc.sanitize_headers(headers)


def _runs(statuses: list[tuple[int, str]]) -> tuple[list[api_svc.RunSummary], list[ww.RunSummary]]:
    t1, t2 = uuid.uuid4(), uuid.uuid4()
    targets = [t1, t2, t1, t2]
    api_runs, worker_runs = [], []
    for target, (attempt, status) in zip(targets, statuses, strict=False):
        rid = uuid.uuid4()
        api_runs.append(api_svc.RunSummary(rid, target, attempt, status))
        worker_runs.append(ww.RunSummary(rid, target, attempt, status))
    return api_runs, worker_runs


@pytest.mark.parametrize(
    "statuses",
    [
        [],
        [(1, "SUCCEEDED")],
        [(1, "FAILED")],
        [(1, "SUCCEEDED"), (1, "SUCCEEDED")],
        [(1, "SUCCEEDED"), (1, "FAILED")],
        [(1, "FAILED"), (1, "SUCCEEDED"), (2, "SUCCEEDED")],  # retry rescued target 1
        [(1, "FAILED"), (1, "SUCCEEDED"), (2, "FAILED")],
        [(1, "SUCCEEDED"), (1, "SUCCEEDED"), (2, "FAILED")],  # latest attempt wins
    ],
)
def test_worker_derive_job_status_matches_api(statuses: list[tuple[int, str]]) -> None:
    api_runs, worker_runs = _runs(statuses)
    assert ww.derive_job_status(worker_runs) == api_svc.derive_job_status(api_runs)


@pytest.mark.parametrize("status", ["QUEUED", "RUNNING"])
def test_both_derive_functions_refuse_unfinished(status: str) -> None:
    api_runs, worker_runs = _runs([(1, status)])
    with pytest.raises(ValueError):
        api_svc.derive_job_status(api_runs)
    with pytest.raises(ValueError):
        ww.derive_job_status(worker_runs)


# --- publisher ---------------------------------------------------------------


class _Sender:
    def __init__(self, fail_for: set[uuid.UUID] | None = None) -> None:
        self.sent: list[tuple[str, list[str], str]] = []
        self._fail = fail_for or set()

    def send_task(self, name: str, args: list[str], queue: str) -> None:
        if uuid.UUID(args[0]) in self._fail:
            raise ConnectionError("broker down")
        self.sent.append((name, args, queue))


def test_publish_sends_only_the_run_id_to_the_scrape_queue() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    sender = _Sender()
    result = publish_runs([a, b], sender=sender)
    assert result == PublishResult(published=[a, b], failed=[])
    assert sender.sent == [
        ("worker.tasks.scrape.scrape_target", [str(a)], "scrape.default"),
        ("worker.tasks.scrape.scrape_target", [str(b)], "scrape.default"),
    ]


def test_publish_reports_broker_failure_instead_of_raising() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    result = publish_runs([a, b], sender=_Sender(fail_for={a}))
    assert result.published == [b]
    assert result.failed == [a]


# --- Phase 5c ---------------------------------------------------------------


def test_reclaim_task_is_registered_and_routed_to_maintenance() -> None:
    celery_app.loader.import_default_modules()
    assert worker_dispatch.RECLAIM_TASK_NAME in celery_app.tasks
    routes = celery_app.conf.task_routes
    assert routes[worker_dispatch.RECLAIM_TASK_NAME]["queue"] == worker_dispatch.QUEUE_MAINTENANCE


def test_retention_tasks_are_registered_and_routed_to_maintenance() -> None:
    celery_app.loader.import_default_modules()
    routes = celery_app.conf.task_routes
    for name in (
        worker_dispatch.RETENTION_RAW_TASK_NAME,
        worker_dispatch.RETENTION_VERSIONS_TASK_NAME,
        worker_dispatch.STORAGE_RECONCILE_TASK_NAME,
        worker_dispatch.REPLAY_TASK_NAME,
    ):
        assert name in celery_app.tasks
        assert routes[name]["queue"] == worker_dispatch.QUEUE_MAINTENANCE


def test_traceback_cap_matches_api_model() -> None:
    assert ww.MAX_TRACEBACK_LENGTH == API_MAX_TRACEBACK


def test_api_default_attempt_budget_is_three_and_bounded() -> None:
    assert Settings.model_fields["job_default_max_attempts"].default == 3
    with pytest.raises(ValueError):
        Settings.model_validate(
            {
                "database_url": "postgresql+asyncpg://u:p@localhost/db",
                "redis_url": "redis://localhost:6379/0",
                "job_default_max_attempts": 0,
            }
        )
