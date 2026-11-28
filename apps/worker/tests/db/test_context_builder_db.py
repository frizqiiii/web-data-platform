"""Integration tests for the worker's ExecutionContext builder — real PostgreSQL.

Status as authored: BLOCKED in the authoring sandbox (no Postgres, no
SQLAlchemy). Run via CI or:

    docker compose up -d postgres redis
    uv run alembic -c migrations/alembic.ini upgrade head
    uv run pytest apps/worker/tests/db -m integration -v

Rows are SEEDED through the API's ORM and persistence service (test
code only — ADR-008 constrains production imports, not tests); the
code under test is `worker.db`, which reads them back through its own
Core tables. That round trip is what proves the two schema
definitions agree on a real database, on top of the drift unit test.
"""

import uuid
from dataclasses import dataclass

import pytest
from app.core.database import AsyncSessionLocal
from app.models.organization import Organization
from app.models.project import Project
from app.models.scrape_run import ScrapeRun
from app.models.scraper import Scraper
from app.models.target import Target
from app.models.user import User
from app.services import execution_history_service as svc
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from worker.core.execution import ExecutionContext
from worker.db.context_builder import (
    ContextInconsistent,
    RunNotFound,
    ScraperNotActive,
    ScraperVersionMismatch,
    TargetUnavailable,
    build_execution_context,
)
from worker.db.engine import worker_engine

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class Seeded:
    user_id: uuid.UUID
    organization_id: uuid.UUID
    project_id: uuid.UUID
    scraper_id: uuid.UUID
    target_id: uuid.UUID
    job_id: uuid.UUID
    run_id: uuid.UUID


async def _seed(db: AsyncSession, *, configuration: dict | None = None) -> Seeded:
    suffix = uuid.uuid4().hex[:12]
    user = User(
        id=uuid.uuid4(),
        email=f"wctx-{suffix}@wdp-test-mail.com",
        password_hash="not-a-real-hash",
        name="Worker Ctx Test",
    )
    org = Organization(id=uuid.uuid4(), name="Worker Ctx Org", slug=f"wctx-org-{suffix}")
    db.add_all([user, org])
    await db.flush()

    project = Project(
        id=uuid.uuid4(),
        organization_id=org.id,
        name="P",
        slug=f"wctx-proj-{suffix}",
        created_by=user.id,
    )
    db.add(project)
    await db.flush()

    scraper = Scraper(
        id=uuid.uuid4(),
        project_id=project.id,
        name="S",
        slug=f"wctx-scraper-{suffix}",
        engine="HTTP",
        configuration={"timeout_seconds": 45} if configuration is None else configuration,
        credential_reference=None,
        status="ACTIVE",
        version=1,
        created_by=user.id,
    )
    db.add(scraper)
    await db.flush()

    target = Target(id=uuid.uuid4(), scraper_id=scraper.id, url=f"https://example.com/{suffix}")
    db.add(target)
    await db.flush()

    job = await svc.create_job(
        db, organization_id=org.id, scraper_id=scraper.id, requested_by=user.id
    )
    await svc.start_job(db, organization_id=org.id, job_id=job.id)
    run = await svc.start_run(db, organization_id=org.id, job_id=job.id, target_id=target.id)
    return Seeded(
        user_id=user.id,
        organization_id=org.id,
        project_id=project.id,
        scraper_id=scraper.id,
        target_id=target.id,
        job_id=job.id,
        run_id=run.id,
    )


async def _new(*, configuration: dict | None = None) -> Seeded:
    async with AsyncSessionLocal() as db:
        seeded = await _seed(db, configuration=configuration)
        await db.commit()
    return seeded


async def _build(run_id: uuid.UUID) -> ExecutionContext:
    async with worker_engine() as engine, engine.connect() as conn:
        return await build_execution_context(conn, run_id)


@pytest.mark.asyncio
async def test_builds_context_from_persisted_run() -> None:
    s = await _new()
    ctx = await _build(s.run_id)

    assert ctx.execution_id == s.run_id
    assert ctx.organization_id == s.organization_id
    assert ctx.project_id == s.project_id
    assert ctx.scraper_id == s.scraper_id
    assert ctx.target_id == s.target_id
    assert ctx.scraper_version == 1
    assert ctx.engine == "HTTP"
    assert ctx.configuration == {"timeout_seconds": 45}
    assert ctx.timeout_seconds == 45
    assert ctx.url.startswith("https://example.com/")
    assert ctx.credential_reference is None
    assert ctx.requested_at.tzinfo is not None


@pytest.mark.asyncio
async def test_empty_configuration_falls_back_to_engine_default_timeout() -> None:
    s = await _new(configuration={})
    assert (await _build(s.run_id)).timeout_seconds == 30


@pytest.mark.asyncio
async def test_url_is_the_run_snapshot_not_the_current_target_url() -> None:
    s = await _new()
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(Target).where(Target.id == s.target_id).values(url="https://example.com/edited")
        )
        await db.commit()
    ctx = await _build(s.run_id)
    assert ctx.url != "https://example.com/edited"


@pytest.mark.asyncio
async def test_unknown_run_id_is_not_found() -> None:
    with pytest.raises(RunNotFound):
        await _build(uuid.uuid4())


@pytest.mark.asyncio
async def test_cross_tenant_contexts_never_mix_identities() -> None:
    a, b = await _new(), await _new()
    ctx_a, ctx_b = await _build(a.run_id), await _build(b.run_id)

    assert (ctx_a.organization_id, ctx_a.project_id, ctx_a.scraper_id, ctx_a.target_id) == (
        a.organization_id,
        a.project_id,
        a.scraper_id,
        a.target_id,
    )
    assert (ctx_b.organization_id, ctx_b.project_id, ctx_b.scraper_id, ctx_b.target_id) == (
        b.organization_id,
        b.project_id,
        b.scraper_id,
        b.target_id,
    )
    assert ctx_a.organization_id != ctx_b.organization_id


@pytest.mark.asyncio
async def test_run_pointing_at_another_tenants_org_is_denied() -> None:
    a, b = await _new(), await _new()
    async with AsyncSessionLocal() as db:
        # Corrupt tenant A's run so it claims tenant B's organization.
        await db.execute(
            update(ScrapeRun)
            .where(ScrapeRun.id == a.run_id)
            .values(organization_id=b.organization_id)
        )
        await db.commit()
    with pytest.raises(ContextInconsistent):
        await _build(a.run_id)


@pytest.mark.asyncio
async def test_run_pointing_at_another_tenants_target_is_denied() -> None:
    a, b = await _new(), await _new()
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(ScrapeRun).where(ScrapeRun.id == a.run_id).values(target_id=b.target_id)
        )
        await db.commit()
    with pytest.raises(ContextInconsistent):
        await _build(a.run_id)


@pytest.mark.asyncio
async def test_deleted_target_is_unavailable() -> None:
    s = await _new()
    async with AsyncSessionLocal() as db:
        target = await db.get(Target, s.target_id)
        assert target is not None
        await db.delete(target)
        await db.commit()
    with pytest.raises(TargetUnavailable):
        await _build(s.run_id)


@pytest.mark.asyncio
async def test_disabled_target_is_unavailable() -> None:
    s = await _new()
    async with AsyncSessionLocal() as db:
        await db.execute(update(Target).where(Target.id == s.target_id).values(enabled=False))
        await db.commit()
    with pytest.raises(TargetUnavailable):
        await _build(s.run_id)


@pytest.mark.asyncio
async def test_scraper_disabled_after_queueing_is_refused() -> None:
    s = await _new()
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(Scraper).where(Scraper.id == s.scraper_id).values(status="DISABLED")
        )
        await db.commit()
    with pytest.raises(ScraperNotActive):
        await _build(s.run_id)


@pytest.mark.asyncio
async def test_scraper_edited_after_job_snapshot_is_refused() -> None:
    s = await _new()
    async with AsyncSessionLocal() as db:
        await db.execute(update(Scraper).where(Scraper.id == s.scraper_id).values(version=2))
        await db.commit()
    with pytest.raises(ScraperVersionMismatch) as info:
        await _build(s.run_id)
    assert (info.value.expected, info.value.actual) == (1, 2)
