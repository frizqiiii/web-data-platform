"""Integration tests for job dispatch — real PostgreSQL.

docker compose up -d postgres
uv run alembic -c migrations/alembic.ini upgrade head
uv run pytest apps/api/tests/integration/test_dispatch_db.py -m integration -v
"""

import asyncio
import uuid
from dataclasses import dataclass
from typing import Any

import pytest
from app.core.database import AsyncSessionLocal
from app.models.job import Job
from app.models.organization import Organization
from app.models.project import Project
from app.models.scrape_run import ScrapeRun
from app.models.scraper import Scraper
from app.models.target import Target
from app.models.user import User
from app.services.dispatch_service import (
    DispatchResult,
    IdempotencyConflict,
    InvalidIdempotencyKey,
    NoEnabledTargets,
    ScraperNotActive,
    ScraperNotFound,
    dispatch_job,
)
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class Tenant:
    user_id: uuid.UUID
    organization_id: uuid.UUID
    scraper_id: uuid.UUID
    target_ids: list[uuid.UUID]


async def _tenant(*, status: str = "ACTIVE", enabled: tuple[bool, ...] = (True,)) -> Tenant:
    suffix = uuid.uuid4().hex[:12]
    async with AsyncSessionLocal() as db:
        user = User(
            id=uuid.uuid4(),
            email=f"disp-{suffix}@wdp-test-mail.com",
            password_hash="not-a-real-hash",
            name="Dispatch Test",
        )
        org = Organization(id=uuid.uuid4(), name="Disp Org", slug=f"disp-org-{suffix}")
        db.add_all([user, org])
        await db.flush()
        project = Project(
            id=uuid.uuid4(),
            organization_id=org.id,
            name="P",
            slug=f"disp-proj-{suffix}",
            created_by=user.id,
        )
        db.add(project)
        await db.flush()
        scraper = Scraper(
            id=uuid.uuid4(),
            project_id=project.id,
            name="S",
            slug=f"disp-scraper-{suffix}",
            engine="HTTP",
            configuration={},
            credential_reference=None,
            status=status,
            version=4,
            created_by=user.id,
        )
        db.add(scraper)
        await db.flush()
        targets = [
            Target(
                id=uuid.uuid4(),
                scraper_id=scraper.id,
                url=f"https://example.test/{suffix}/{i}",
                enabled=e,
            )
            for i, e in enumerate(enabled)
        ]
        db.add_all(targets)
        await db.commit()
    return Tenant(user.id, org.id, scraper.id, [t.id for t in targets])


async def _dispatch(t: Tenant, **kw: Any) -> DispatchResult:
    async with AsyncSessionLocal() as db:
        try:
            result = await dispatch_job(
                db,
                organization_id=kw.pop("organization_id", t.organization_id),
                scraper_id=kw.pop("scraper_id", t.scraper_id),
                requested_by=t.user_id,
                max_attempts=kw.pop("max_attempts", 3),
                **kw,
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise
    return result


@pytest.mark.asyncio
async def test_creates_queued_job_and_one_queued_run_per_enabled_target() -> None:
    t = await _tenant(enabled=(True, False, True))
    result = await _dispatch(t)

    assert result.created is True
    assert len(result.run_ids) == 2
    async with AsyncSessionLocal() as db:
        job = (await db.execute(select(Job).where(Job.id == result.job.id))).scalar_one()
        runs = (
            (await db.execute(select(ScrapeRun).where(ScrapeRun.job_id == job.id))).scalars().all()
        )
    assert (job.status, job.scraper_version, job.max_attempts) == ("QUEUED", 4, 3)
    assert job.requested_by == t.user_id
    assert {r.target_id for r in runs} == {t.target_ids[0], t.target_ids[2]}  # disabled skipped
    assert all(
        (r.status, r.attempt_number, r.started_at, r.organization_id)
        == ("QUEUED", 1, None, t.organization_id)
        for r in runs
    )


@pytest.mark.asyncio
async def test_other_tenant_scraper_is_not_found() -> None:
    victim = await _tenant()
    attacker = await _tenant()
    with pytest.raises(ScraperNotFound):
        await _dispatch(attacker, scraper_id=victim.scraper_id)
    with pytest.raises(ScraperNotFound):
        await _dispatch(victim, organization_id=attacker.organization_id)
    async with AsyncSessionLocal() as db:
        count = await db.scalar(
            select(func.count()).select_from(Job).where(Job.scraper_id == victim.scraper_id)
        )
    assert count == 0


@pytest.mark.asyncio
async def test_missing_scraper_looks_identical_to_foreign_scraper() -> None:
    t = await _tenant()
    with pytest.raises(ScraperNotFound):
        await _dispatch(t, scraper_id=uuid.uuid4())


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["DRAFT", "DISABLED", "ARCHIVED"])
async def test_inactive_scraper_is_rejected(status: str) -> None:
    t = await _tenant(status=status)
    with pytest.raises(ScraperNotActive):
        await _dispatch(t)


@pytest.mark.asyncio
async def test_zero_enabled_targets_is_rejected_and_creates_nothing() -> None:
    t = await _tenant(enabled=(False,))
    with pytest.raises(NoEnabledTargets):
        await _dispatch(t)
    async with AsyncSessionLocal() as db:
        count = await db.scalar(
            select(func.count()).select_from(Job).where(Job.scraper_id == t.scraper_id)
        )
    assert count == 0


@pytest.mark.asyncio
async def test_same_key_same_scraper_returns_existing_job_without_new_rows() -> None:
    t = await _tenant(enabled=(True, True))
    first = await _dispatch(t, idempotency_key="key-1")
    second = await _dispatch(t, idempotency_key="key-1")

    assert (first.created, second.created) == (True, False)
    assert second.job.id == first.job.id
    assert sorted(second.run_ids) == sorted(first.run_ids)
    async with AsyncSessionLocal() as db:
        jobs = await db.scalar(
            select(func.count()).select_from(Job).where(Job.scraper_id == t.scraper_id)
        )
    assert jobs == 1


@pytest.mark.asyncio
async def test_same_key_different_scraper_conflicts() -> None:
    a = await _tenant()
    async with AsyncSessionLocal() as db:
        other = Scraper(
            id=uuid.uuid4(),
            project_id=(
                await db.execute(select(Scraper.project_id).where(Scraper.id == a.scraper_id))
            ).scalar_one(),
            name="S2",
            slug=f"disp-s2-{uuid.uuid4().hex[:10]}",
            engine="HTTP",
            configuration={},
            credential_reference=None,
            status="ACTIVE",
            version=1,
            created_by=a.user_id,
        )
        db.add(other)
        await db.flush()
        db.add(Target(id=uuid.uuid4(), scraper_id=other.id, url="https://example.test/x"))
        await db.commit()
        other_id = other.id

    await _dispatch(a, idempotency_key="shared-key")
    with pytest.raises(IdempotencyConflict):
        await _dispatch(a, scraper_id=other_id, idempotency_key="shared-key")


@pytest.mark.asyncio
async def test_idempotency_keys_are_scoped_per_organization() -> None:
    a, b = await _tenant(), await _tenant()
    ra = await _dispatch(a, idempotency_key="same-key")
    rb = await _dispatch(b, idempotency_key="same-key")
    assert ra.created and rb.created and ra.job.id != rb.job.id


@pytest.mark.asyncio
async def test_concurrent_requests_with_same_key_create_one_job() -> None:
    t = await _tenant()
    results = await asyncio.gather(
        *(_dispatch(t, idempotency_key="race") for _ in range(6)), return_exceptions=True
    )
    outcomes = [r for r in results if isinstance(r, DispatchResult)]
    assert len(outcomes) == len(results), results  # no exceptions
    assert [r.created for r in outcomes].count(True) == 1
    assert len({r.job.id for r in outcomes}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["", "x" * 129])
async def test_invalid_idempotency_key_is_rejected(key: str) -> None:
    t = await _tenant()
    with pytest.raises(InvalidIdempotencyKey):
        await _dispatch(t, idempotency_key=key)


@pytest.mark.asyncio
async def test_database_enforces_partial_unique_key_but_allows_many_nulls() -> None:
    t = await _tenant()
    await _dispatch(t)
    await _dispatch(t)  # two jobs without a key: allowed
    async with AsyncSessionLocal() as db:
        db.add(
            Job(
                id=uuid.uuid4(),
                organization_id=t.organization_id,
                project_id=(
                    await db.execute(select(Scraper.project_id).where(Scraper.id == t.scraper_id))
                ).scalar_one(),
                scraper_id=t.scraper_id,
                scraper_version=1,
                status="QUEUED",
                idempotency_key="dup",
                max_attempts=1,
            )
        )
        await db.flush()
        db.add(
            Job(
                id=uuid.uuid4(),
                organization_id=t.organization_id,
                project_id=(
                    await db.execute(select(Scraper.project_id).where(Scraper.id == t.scraper_id))
                ).scalar_one(),
                scraper_id=t.scraper_id,
                scraper_version=1,
                status="QUEUED",
                idempotency_key="dup",
                max_attempts=1,
            )
        )
        with pytest.raises(IntegrityError):
            await db.flush()
