"""A scheduled dispatch must write the same rows as the API's dispatch_job
(ADR-015 D2): the scheduler re-implements the inserts without importing the
API, and this test is what keeps the two from drifting apart.

Real PostgreSQL; see test_dispatch_db.py for how to run.
"""

import os
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from app.core.database import AsyncSessionLocal
from app.models.job import Job
from app.models.organization import Organization
from app.models.project import Project
from app.models.schedule import Schedule
from app.models.scrape_run import ScrapeRun
from app.models.scraper import Scraper
from app.models.target import Target
from app.models.user import User
from app.services.dispatch_service import dispatch_job
from scheduler.dispatch import run_due_schedules
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("cleanup_scheduler_test_data"),
]

NOW = datetime(2031, 6, 1, 12, 0, 30, tzinfo=UTC)
FIRE = datetime(2031, 6, 1, 12, 0, 0, tzinfo=UTC)


def _job_shape(job: Job) -> dict[str, Any]:
    return {
        "organization_id": job.organization_id,
        "project_id": job.project_id,
        "scraper_id": job.scraper_id,
        "scraper_version": job.scraper_version,
        "status": job.status,
        "max_attempts": job.max_attempts,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


def _run_shape(run: ScrapeRun) -> tuple[Any, ...]:
    return (
        run.organization_id,
        run.target_id,
        run.target_url,
        run.attempt_number,
        run.status,
        run.engine,
        run.started_at,
        run.finished_at,
        run.not_before,
        run.error_category,
    )


@pytest.mark.asyncio
async def test_scheduled_dispatch_matches_api_dispatch() -> None:
    suffix = uuid.uuid4().hex[:12]
    async with AsyncSessionLocal() as db:
        user = User(
            id=uuid.uuid4(),
            email=f"equiv-{suffix}@wdp-test-mail.com",
            password_hash="not-a-real-hash",
            name="Equivalence Test",
        )
        org = Organization(id=uuid.uuid4(), name="Equiv Org", slug=f"equiv-org-{suffix}")
        db.add_all([user, org])
        await db.flush()
        project = Project(
            id=uuid.uuid4(),
            organization_id=org.id,
            name="P",
            slug=f"equiv-proj-{suffix}",
            created_by=user.id,
        )
        db.add(project)
        await db.flush()
        scraper = Scraper(
            id=uuid.uuid4(),
            project_id=project.id,
            name="S",
            slug=f"equiv-scraper-{suffix}",
            engine="HTTP",
            configuration={"timeout_seconds": 30},
            credential_reference=None,
            status="ACTIVE",
            version=2,
            created_by=user.id,
        )
        db.add(scraper)
        await db.flush()
        db.add_all(
            [
                Target(id=uuid.uuid4(), scraper_id=scraper.id, url=f"https://e.test/{suffix}/a"),
                Target(
                    id=uuid.uuid4(),
                    scraper_id=scraper.id,
                    url=f"https://e.test/{suffix}/b",
                    priority=5,
                ),
                Target(
                    id=uuid.uuid4(),
                    scraper_id=scraper.id,
                    url=f"https://e.test/{suffix}/off",
                    enabled=False,
                ),
            ]
        )
        schedule = Schedule(
            id=uuid.uuid4(),
            organization_id=org.id,
            project_id=project.id,
            scraper_id=scraper.id,
            cron_expression="0 * * * *",
            timezone="UTC",
            next_run_at=FIRE,
        )
        db.add(schedule)
        await db.flush()
        api_result = await dispatch_job(
            db,
            organization_id=org.id,
            scraper_id=scraper.id,
            requested_by=user.id,
            max_attempts=3,
        )
        await db.commit()
        api_job_id, api_run_ids = api_result.job.id, api_result.run_ids

    engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
    try:
        ticked = await run_due_schedules(
            engine, max_attempts=3, now=NOW, only_schedule_ids=[schedule.id]
        )
    finally:
        await engine.dispose()
    assert len(ticked.dispatched) == 1
    sched_job_id, sched_run_ids = ticked.dispatched[0].job_id, ticked.dispatched[0].run_ids

    async with AsyncSessionLocal() as db:
        api_job = (await db.execute(select(Job).where(Job.id == api_job_id))).scalar_one()
        sched_job = (await db.execute(select(Job).where(Job.id == sched_job_id))).scalar_one()
        api_runs = (await db.scalars(select(ScrapeRun).where(ScrapeRun.id.in_(api_run_ids)))).all()
        sched_runs = (
            await db.scalars(select(ScrapeRun).where(ScrapeRun.id.in_(sched_run_ids)))
        ).all()

    assert _job_shape(api_job) == _job_shape(sched_job)
    assert len(api_runs) == len(sched_runs) == 2  # the disabled target is excluded
    assert sorted(map(_run_shape, api_runs), key=repr) == sorted(
        map(_run_shape, sched_runs), key=repr
    )
    # The only intended differences:
    assert sched_job.schedule_id == schedule.id and api_job.schedule_id is None
    assert sched_job.requested_by is None and api_job.requested_by == user.id
    assert api_job.idempotency_key is None and sched_job.idempotency_key is not None
