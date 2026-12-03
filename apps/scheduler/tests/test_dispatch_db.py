"""Integration tests for schedule claim + dispatch (real PostgreSQL).

    docker compose up -d postgres redis
    uv run alembic -c migrations/alembic.ini upgrade head
    uv run pytest apps/scheduler/tests -m integration -v

Seeding goes through the API's ORM models (test code only; ADR-008 binds
production imports). Every call passes `only_schedule_ids` so tests never
touch schedules left by other tests, and a fixed `now`, so nothing here
depends on the wall clock. No network access, no broker.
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
from scheduler.dispatch import Outcome, TickResult, run_due_schedules
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from packages.scheduling.firetime import idempotency_key

pytestmark = [
    pytest.mark.integration,
    pytest.mark.usefixtures("cleanup_scheduler_test_data"),
]

NOW = datetime(2031, 6, 1, 12, 0, 30, tzinfo=UTC)
FIRE = datetime(2031, 6, 1, 12, 0, 0, tzinfo=UTC)
NEXT_HOUR = datetime(2031, 6, 1, 13, 0, 0, tzinfo=UTC)


def _engine() -> AsyncEngine:
    return create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool)


async def _seed(
    *,
    targets: int = 2,
    scraper_status: str = "ACTIVE",
    cron: str = "0 * * * *",
    timezone: str = "UTC",
    policy: str = "SKIP",
    grace: int = 3600,
    enabled: bool = True,
    next_run_at: datetime | None = FIRE,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Returns (schedule_id, scraper_id, organization_id)."""
    suffix = uuid.uuid4().hex[:12]
    async with AsyncSessionLocal() as db:
        user = User(
            id=uuid.uuid4(),
            email=f"sched-{suffix}@wdp-test-mail.com",
            password_hash="not-a-real-hash",
            name="Scheduler Test",
        )
        org = Organization(id=uuid.uuid4(), name="Sched Org", slug=f"sched-org-{suffix}")
        db.add_all([user, org])
        await db.flush()
        project = Project(
            id=uuid.uuid4(),
            organization_id=org.id,
            name="P",
            slug=f"sched-proj-{suffix}",
            created_by=user.id,
        )
        db.add(project)
        await db.flush()
        scraper = Scraper(
            id=uuid.uuid4(),
            project_id=project.id,
            name="S",
            slug=f"sched-scraper-{suffix}",
            engine="HTTP",
            configuration={"timeout_seconds": 30},
            credential_reference=None,
            status=scraper_status,
            version=3,
            created_by=user.id,
        )
        db.add(scraper)
        await db.flush()
        db.add_all(
            Target(id=uuid.uuid4(), scraper_id=scraper.id, url=f"https://example.test/{suffix}/{i}")
            for i in range(targets)
        )
        schedule = Schedule(
            id=uuid.uuid4(),
            organization_id=org.id,
            project_id=project.id,
            scraper_id=scraper.id,
            cron_expression=cron,
            timezone=timezone,
            enabled=enabled,
            misfire_policy=policy,
            misfire_grace_seconds=grace,
            next_run_at=next_run_at,
            created_by=user.id,
        )
        db.add(schedule)
        await db.commit()
    return schedule.id, scraper.id, org.id


async def _jobs(schedule_id: uuid.UUID) -> list[Job]:
    async with AsyncSessionLocal() as db:
        rows = await db.scalars(select(Job).where(Job.schedule_id == schedule_id))
        return list(rows.all())


async def _runs(job_id: uuid.UUID) -> list[ScrapeRun]:
    async with AsyncSessionLocal() as db:
        rows = await db.scalars(select(ScrapeRun).where(ScrapeRun.job_id == job_id))
        return list(rows.all())


async def _schedule(schedule_id: uuid.UUID) -> Schedule:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(Schedule).where(Schedule.id == schedule_id))).scalar_one()


async def _tick(
    schedule_ids: list[uuid.UUID],
    *,
    now: datetime = NOW,
    engine: AsyncEngine | None = None,
) -> TickResult:
    own = engine is None
    eng = engine if engine is not None else _engine()
    try:
        return await run_due_schedules(eng, max_attempts=3, now=now, only_schedule_ids=schedule_ids)
    finally:
        if own:
            await eng.dispose()


@pytest.mark.asyncio
async def test_due_schedule_dispatches_one_job_with_runs_and_lineage() -> None:
    sid, scraper_id, org_id = await _seed(targets=2)

    result = await _tick([sid])

    assert [o for _, o in result.outcomes] == [Outcome.DISPATCHED]
    jobs = await _jobs(sid)
    assert len(jobs) == 1
    job = jobs[0]
    assert (job.status, job.scraper_version, job.max_attempts) == ("QUEUED", 3, 3)
    assert (job.organization_id, job.scraper_id, job.requested_by) == (org_id, scraper_id, None)
    assert job.idempotency_key == idempotency_key(sid, FIRE)
    runs = await _runs(job.id)
    assert len(runs) == 2
    assert {(r.status, r.attempt_number, r.engine) for r in runs} == {("QUEUED", 1, "HTTP")}
    assert {r.id for r in runs} == set(result.run_ids)
    schedule = await _schedule(sid)
    assert schedule.next_run_at == NEXT_HOUR
    assert schedule.last_run_at == FIRE


@pytest.mark.asyncio
async def test_second_tick_does_not_dispatch_again() -> None:
    sid, _, _ = await _seed()
    await _tick([sid])
    again = await _tick([sid])
    assert again.outcomes == []
    assert len(await _jobs(sid)) == 1


@pytest.mark.asyncio
async def test_not_due_and_disabled_schedules_are_ignored() -> None:
    future, _, _ = await _seed(next_run_at=NOW + timedelta(hours=1))
    disabled, _, _ = await _seed(enabled=False)
    result = await _tick([future, disabled])
    assert result.outcomes == []
    assert await _jobs(future) == [] and await _jobs(disabled) == []


@pytest.mark.asyncio
async def test_late_fire_is_skipped_under_skip_policy_and_advances() -> None:
    sid, _, _ = await _seed(policy="SKIP")
    result = await _tick([sid], now=FIRE + timedelta(minutes=30))
    assert [o for _, o in result.outcomes] == [Outcome.SKIPPED_MISFIRE]
    assert await _jobs(sid) == []
    schedule = await _schedule(sid)
    assert schedule.next_run_at == NEXT_HOUR
    assert schedule.last_run_at == FIRE


@pytest.mark.asyncio
async def test_run_once_policy_catches_up_within_grace() -> None:
    sid, _, _ = await _seed(policy="RUN_ONCE", grace=3600)
    result = await _tick([sid], now=FIRE + timedelta(minutes=30))
    assert [o for _, o in result.outcomes] == [Outcome.DISPATCHED]
    assert len(await _jobs(sid)) == 1


@pytest.mark.asyncio
async def test_inactive_scraper_is_skipped_and_advances() -> None:
    sid, _, _ = await _seed(scraper_status="DISABLED")
    result = await _tick([sid])
    assert [o for _, o in result.outcomes] == [Outcome.SKIPPED_SCRAPER_INACTIVE]
    assert await _jobs(sid) == []
    assert (await _schedule(sid)).next_run_at == NEXT_HOUR


@pytest.mark.asyncio
async def test_scraper_without_enabled_targets_is_skipped() -> None:
    sid, scraper_id, _ = await _seed(targets=2)
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(Target).where(Target.scraper_id == scraper_id).values(enabled=False)
        )
        await db.commit()
    result = await _tick([sid])
    assert [o for _, o in result.outcomes] == [Outcome.SKIPPED_NO_TARGETS]
    assert await _jobs(sid) == []


@pytest.mark.asyncio
async def test_invalid_cron_stops_the_schedule_without_raising() -> None:
    sid, _, _ = await _seed(cron="not a cron")
    result = await _tick([sid])
    assert [o for _, o in result.outcomes] == [Outcome.INVALID_SCHEDULE]
    assert await _jobs(sid) == []
    assert (await _schedule(sid)).next_run_at is None


@pytest.mark.asyncio
async def test_existing_job_for_the_same_fire_is_not_duplicated() -> None:
    """Layer-2 backstop: the unique idempotency key admits one job per fire
    even when layer 1 is bypassed (here: the job already exists)."""
    sid, scraper_id, org_id = await _seed()
    async with AsyncSessionLocal() as db:
        schedule = await db.get(Schedule, sid)
        assert schedule is not None
        db.add(
            Job(
                id=uuid.uuid4(),
                organization_id=org_id,
                project_id=schedule.project_id,
                scraper_id=scraper_id,
                scraper_version=3,
                status="QUEUED",
                schedule_id=sid,
                idempotency_key=idempotency_key(sid, FIRE),
                max_attempts=3,
            )
        )
        await db.commit()

    result = await _tick([sid])

    assert [o for _, o in result.outcomes] == [Outcome.SKIPPED_DUPLICATE]
    assert result.dispatched == []
    assert len(await _jobs(sid)) == 1
    assert (await _schedule(sid)).next_run_at == NEXT_HOUR


@pytest.mark.asyncio
async def test_concurrent_scheduler_instances_never_duplicate_a_job() -> None:
    """ADR-015 acceptance: several scheduler instances (separate engines and
    connections) ticking at the same moment produce EXACTLY one job per
    schedule and one run per target."""
    schedules = [await _seed(targets=2) for _ in range(10)]
    ids = [s[0] for s in schedules]
    engines = [_engine() for _ in range(8)]
    try:
        results = await asyncio.gather(*(_tick(ids, engine=e) for e in engines))
    finally:
        for e in engines:
            await e.dispose()

    dispatched = [d for r in results for d in r.dispatched]
    assert len(dispatched) == len(ids)
    assert {d.schedule_id for d in dispatched} == set(ids)
    for sid in ids:
        jobs = await _jobs(sid)
        assert len(jobs) == 1, f"schedule {sid} produced {len(jobs)} jobs"
        assert len(await _runs(jobs[0].id)) == 2
        assert (await _schedule(sid)).next_run_at == NEXT_HOUR
    async with AsyncSessionLocal() as db:
        total = await db.scalar(
            select(func.count()).select_from(Job).where(Job.schedule_id.in_(ids))
        )
    assert total == len(ids)
