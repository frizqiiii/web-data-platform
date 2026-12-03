"""End-to-end: a due schedule is dispatched by the scheduler, published to
the REAL broker, executed by a REAL (in-process, solo-pool) Celery worker and
recorded in PostgreSQL. Phase 6 acceptance: scheduled runs go through the same
pipeline as manual ones (the 5d e2e proves the manual side).

Only the engine adapter is scripted (SSRF blocks loopback; no live sites,
§79). Time limits are not covered (solo pool).

    docker compose up -d postgres redis
    uv run alembic -c migrations/alembic.ini upgrade head
    uv run pytest apps/scheduler/tests/test_scheduler_e2e.py -m integration -v
"""

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta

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
from celery.contrib.testing.worker import start_worker
from scheduler.dispatch import run_due_schedules
from scheduler.publisher import CelerySender, publish_runs
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from worker.core.execution import ExecutionContext, ExecutionResult
from worker.engines.base import EngineAdapter
from worker.main import app as celery_app
from worker.tasks import scrape as scrape_module

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("cleanup_scheduler_test_data"),
]


class _Adapter:
    async def execute(self, context: ExecutionContext) -> ExecutionResult:
        return ExecutionResult(
            success=True,
            engine=context.engine,
            final_url=context.url,
            http_status=200,
            content_type="text/html",
            response_size_bytes=1,
            duration_ms=1,
            safe_response_headers={},
            error=None,
        )


class _Resolver:
    def resolve(self, engine: str) -> EngineAdapter:
        return _Adapter()


@pytest.mark.asyncio
async def test_scheduled_job_is_executed_by_a_real_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scrape_module, "build_engine_resolver", lambda: _Resolver())
    sfx = uuid.uuid4().hex[:12]
    async with AsyncSessionLocal() as db:
        user = User(
            id=uuid.uuid4(),
            email=f"sched-e2e-{sfx}@wdp-test-mail.com",
            password_hash="not-a-real-hash",
            name="Scheduler E2E",
        )
        org = Organization(id=uuid.uuid4(), name="E2E Org", slug=f"sched-e2e-org-{sfx}")
        db.add_all([user, org])
        await db.flush()
        project = Project(
            id=uuid.uuid4(),
            organization_id=org.id,
            name="P",
            slug=f"sched-e2e-proj-{sfx}",
            created_by=user.id,
        )
        db.add(project)
        await db.flush()
        scraper = Scraper(
            id=uuid.uuid4(),
            project_id=project.id,
            name="S",
            slug=f"sched-e2e-scraper-{sfx}",
            engine="HTTP",
            configuration={"timeout_seconds": 30},
            credential_reference=None,
            status="ACTIVE",
            version=1,
            created_by=user.id,
        )
        db.add(scraper)
        await db.flush()
        db.add_all(
            Target(id=uuid.uuid4(), scraper_id=scraper.id, url=f"https://example.test/{sfx}/{i}")
            for i in range(2)
        )
        schedule = Schedule(
            id=uuid.uuid4(),
            organization_id=org.id,
            project_id=project.id,
            scraper_id=scraper.id,
            cron_expression="0 * * * *",
            timezone="UTC",
            next_run_at=datetime.now(UTC) - timedelta(seconds=10),
        )
        db.add(schedule)
        await db.commit()

    engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
    try:
        with start_worker(celery_app, pool="solo", perform_ping_check=False, loglevel="WARNING"):
            tick = await run_due_schedules(engine, max_attempts=3, only_schedule_ids=[schedule.id])
            assert len(tick.dispatched) == 1
            published = await asyncio.to_thread(
                publish_runs, tick.run_ids, sender=CelerySender(os.environ["REDIS_URL"])
            )
            assert published.failed == []
            job_id = tick.dispatched[0].job_id

            status = None
            for _ in range(60):
                async with AsyncSessionLocal() as db:
                    status = (
                        await db.execute(select(Job.status).where(Job.id == job_id))
                    ).scalar_one()
                if status in ("SUCCEEDED", "FAILED"):
                    break
                await asyncio.sleep(0.5)
    finally:
        await engine.dispose()

    assert status == "SUCCEEDED"
    async with AsyncSessionLocal() as db:
        runs = (await db.scalars(select(ScrapeRun).where(ScrapeRun.job_id == job_id))).all()
        job = (await db.execute(select(Job).where(Job.id == job_id))).scalar_one()
    assert [r.status for r in runs] == ["SUCCEEDED", "SUCCEEDED"]
    assert all(r.http_status == 200 and r.error_category is None for r in runs)
    assert job.schedule_id == schedule.id and job.requested_by is None
