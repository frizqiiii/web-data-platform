"""End-to-end through a REAL Celery worker, REAL Redis and REAL PostgreSQL.

API dispatch -> commit -> publish (Celery client, queue scrape.default)
-> in-process Celery worker (solo pool, own thread) consumes the message
-> `scrape_target` -> outcome and job status in PostgreSQL.

Only the engine adapter is scripted (SSRF blocks loopback; no live
websites, §79). Status as authored: UNVERIFIED in the authoring sandbox
(no Redis/Postgres there). The solo pool does not enforce soft/hard
time limits, so time-limit behaviour is NOT covered here.

    docker compose up -d postgres redis
    uv run pytest apps/worker/tests/tasks/test_scrape_celery_e2e.py -m integration -v
"""

import asyncio
import random
import uuid

import pytest
from app.core.database import AsyncSessionLocal
from app.models.job import Job
from app.models.organization import Organization
from app.models.project import Project
from app.models.scrape_run import ScrapeRun
from app.models.scraper import Scraper
from app.models.target import Target
from app.models.user import User
from app.services.dispatch_service import dispatch_job
from app.services.job_publisher import publish_runs
from celery.contrib.testing.worker import start_worker
from sqlalchemy import select
from worker.core.errors import ErrorCategory
from worker.core.execution import ExecutionContext, ExecutionError, ExecutionResult
from worker.core.retry import RetryPolicy
from worker.engines.base import EngineAdapter
from worker.main import app as celery_app
from worker.tasks import scrape as scrape_module

pytestmark = pytest.mark.integration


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


async def _seed_and_dispatch() -> tuple[uuid.UUID, list[uuid.UUID]]:
    suffix = uuid.uuid4().hex[:12]
    async with AsyncSessionLocal() as db:
        user = User(
            id=uuid.uuid4(),
            email=f"e2e-{suffix}@wdp-test-mail.com",
            password_hash="not-a-real-hash",
            name="E2E",
        )
        org = Organization(id=uuid.uuid4(), name="E2E Org", slug=f"e2e-org-{suffix}")
        db.add_all([user, org])
        await db.flush()
        project = Project(
            id=uuid.uuid4(),
            organization_id=org.id,
            name="P",
            slug=f"e2e-proj-{suffix}",
            created_by=user.id,
        )
        db.add(project)
        await db.flush()
        scraper = Scraper(
            id=uuid.uuid4(),
            project_id=project.id,
            name="S",
            slug=f"e2e-scraper-{suffix}",
            engine="HTTP",
            configuration={},
            credential_reference=None,
            status="ACTIVE",
            version=1,
            created_by=user.id,
        )
        db.add(scraper)
        await db.flush()
        db.add_all(
            Target(id=uuid.uuid4(), scraper_id=scraper.id, url=f"https://example.test/{suffix}/{i}")
            for i in range(2)
        )
        await db.flush()
        result = await dispatch_job(
            db,
            organization_id=org.id,
            scraper_id=scraper.id,
            requested_by=user.id,
            max_attempts=3,
        )
        await db.commit()
    return result.job.id, result.run_ids


@pytest.mark.asyncio
async def test_published_runs_are_consumed_by_a_real_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scrape_module, "build_engine_resolver", lambda: _Resolver())
    job_id, run_ids = await _seed_and_dispatch()

    with start_worker(celery_app, pool="solo", perform_ping_check=False, loglevel="WARNING"):
        published = publish_runs(run_ids)
        assert published.failed == []

        job_status = None
        for _ in range(60):
            async with AsyncSessionLocal() as db:
                job_status = (
                    await db.execute(select(Job.status).where(Job.id == job_id))
                ).scalar_one()
            if job_status in ("SUCCEEDED", "FAILED"):
                break
            await asyncio.sleep(0.5)

    assert job_status == "SUCCEEDED"
    async with AsyncSessionLocal() as db:
        statuses = (
            (await db.execute(select(ScrapeRun.status).where(ScrapeRun.job_id == job_id)))
            .scalars()
            .all()
        )
    assert sorted(statuses) == ["SUCCEEDED", "SUCCEEDED"]


class _FlakyAdapter:
    """Fails once with a transient error, then succeeds."""

    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, context: ExecutionContext) -> ExecutionResult:
        self.calls += 1
        if self.calls == 1:
            return ExecutionResult(
                success=False,
                engine=context.engine,
                final_url=None,
                http_status=None,
                content_type=None,
                response_size_bytes=None,
                duration_ms=1,
                safe_response_headers={},
                error=ExecutionError(
                    category=ErrorCategory.CONNECTION_FAILURE,
                    message="scripted transient failure",
                    retryable=True,
                ),
            )
        return await _Adapter().execute(context)


@pytest.mark.asyncio
async def test_transient_failure_is_retried_through_the_real_broker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    flaky = _FlakyAdapter()

    class _FlakyResolver:
        def resolve(self, engine: str) -> EngineAdapter:
            return flaky

    monkeypatch.setattr(scrape_module, "build_engine_resolver", lambda: _FlakyResolver())
    # Tiny backoff so the countdown message becomes due almost immediately.
    monkeypatch.setattr(
        scrape_module,
        "build_retry_policy",
        lambda: RetryPolicy(base_seconds=0.2, cap_seconds=0.5, rng=random.Random(1)),
    )
    job_id, run_ids = await _seed_and_dispatch()

    with start_worker(celery_app, pool="solo", perform_ping_check=False, loglevel="WARNING"):
        assert publish_runs(run_ids[:1]).failed == []
        publish_runs(run_ids[1:])  # second target runs normally

        job_status = None
        for _ in range(80):
            async with AsyncSessionLocal() as db:
                job_status = (
                    await db.execute(select(Job.status).where(Job.id == job_id))
                ).scalar_one()
            if job_status in ("SUCCEEDED", "FAILED"):
                break
            await asyncio.sleep(0.5)

    assert job_status == "SUCCEEDED"
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(ScrapeRun.attempt_number, ScrapeRun.status).where(ScrapeRun.job_id == job_id)
            )
        ).all()
    assert sorted(tuple(r) for r in rows) == [(1, "FAILED"), (1, "SUCCEEDED"), (2, "SUCCEEDED")]
