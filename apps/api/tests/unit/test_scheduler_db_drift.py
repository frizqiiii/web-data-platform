"""Drift guard: scheduler/db definitions and constants vs the API models and
the worker (ADR-015 D2). The scheduler must not import `app.*` or `worker.*`
in production code; this is the one place both sides are imported."""

import pytest
from app.core.config import Settings
from app.models.job import Job, JobStatus
from app.models.project import Project
from app.models.schedule import Schedule
from app.models.scrape_run import MAX_URL_LENGTH, ScrapeRun, ScrapeRunStatus
from app.models.scraper import Scraper, ScraperStatus
from app.models.target import Target
from app.services import dispatch_service
from scheduler import loop as sched_loop
from scheduler import publisher as sched_publisher
from scheduler.config import SchedulerSettings
from scheduler.db import tables as st
from sqlalchemy import Table
from worker.core import dispatch as worker_dispatch

_PAIRS = [
    (st.projects, Project),
    (st.scrapers, Scraper),
    (st.targets, Target),
    (st.schedules, Schedule),
    (st.jobs, Job),
    (st.scrape_runs, ScrapeRun),
]


@pytest.mark.parametrize(("sched_table", "model"), _PAIRS, ids=[t.name for t, _ in _PAIRS])
def test_scheduler_table_matches_api_model(sched_table: Table, model: type) -> None:
    api_table = model.__table__  # type: ignore[attr-defined]
    assert sched_table.name == api_table.name
    for column in sched_table.columns:
        where = f"{sched_table.name}.{column.name}"
        assert column.name in api_table.c, f"{where} not in API model"
        api_col = api_table.c[column.name]
        assert type(column.type) is type(api_col.type), f"{where}: type class differs"
        assert column.nullable == api_col.nullable, f"{where}: nullability differs"
        assert column.primary_key == api_col.primary_key, f"{where}: primary key differs"
        assert getattr(column.type, "length", None) == getattr(api_col.type, "length", None), (
            f"{where}: length differs"
        )
        assert getattr(column.type, "timezone", None) == getattr(api_col.type, "timezone", None), (
            f"{where}: timezone-awareness differs"
        )


def test_status_and_limit_literals_match_api() -> None:
    assert ScraperStatus.ACTIVE.value == st.SCRAPER_STATUS_ACTIVE
    assert JobStatus.QUEUED.value == st.JOB_STATUS_QUEUED
    assert ScrapeRunStatus.QUEUED.value == st.RUN_STATUS_QUEUED
    assert st.MAX_URL_LENGTH == MAX_URL_LENGTH
    assert st.MAX_IDEMPOTENCY_KEY_LENGTH == dispatch_service.MAX_IDEMPOTENCY_KEY_LENGTH


def test_publisher_constants_match_worker() -> None:
    assert sched_publisher.SCRAPE_TARGET_TASK_NAME == worker_dispatch.SCRAPE_TARGET_TASK_NAME
    assert sched_publisher.QUEUE_SCRAPE_DEFAULT == worker_dispatch.QUEUE_SCRAPE_DEFAULT


def test_sweeper_trigger_constants_match_worker() -> None:
    assert sched_loop.RECLAIM_TASK_NAME == worker_dispatch.RECLAIM_TASK_NAME
    assert sched_loop.QUEUE_MAINTENANCE == worker_dispatch.QUEUE_MAINTENANCE


def test_default_retry_budget_matches_api() -> None:
    api_default = Settings.model_fields["job_default_max_attempts"].default
    sched_default = SchedulerSettings.model_fields["job_default_max_attempts"].default
    assert sched_default == api_default
