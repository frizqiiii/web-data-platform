"""Integration tests for the scrape task core (`execute_run`) — real PostgreSQL.

Rows are seeded through the API's dispatch service (test code only,
ADR-008 constrains production imports). Engine adapters are SCRIPTED
fakes injected through the resolver seam: SSRF protection blocks
loopback and no test may touch a live website (§79). Postgres and the
worker write path are real; HTTP engine behaviour is NOT exercised here.

    docker compose up -d postgres redis
    uv run alembic -c migrations/alembic.ini upgrade head
    uv run pytest apps/worker/tests/tasks -m integration -v
"""

import asyncio
import uuid
from collections.abc import Callable
from dataclasses import dataclass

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
from sqlalchemy import select, update
from worker.core.errors import ErrorCategory
from worker.core.execution import ExecutionContext, ExecutionError, ExecutionResult
from worker.engines.base import EngineAdapter
from worker.engines.resolver import UnknownEngineError
from worker.tasks.scrape import RunDisposition, execute_run

pytestmark = pytest.mark.integration


def ok_result() -> ExecutionResult:
    return ExecutionResult(
        success=True,
        engine="HTTP",
        final_url="https://example.test/final",
        http_status=200,
        content_type="text/html",
        response_size_bytes=123,
        duration_ms=7,
        safe_response_headers={"Content-Type": "text/html", "Set-Cookie": "secret=1"},
        error=None,
    )


def fail_result(category: ErrorCategory, retryable: bool) -> ExecutionResult:
    return ExecutionResult(
        success=False,
        engine="HTTP",
        final_url=None,
        http_status=None,
        content_type=None,
        response_size_bytes=None,
        duration_ms=5,
        safe_response_headers={},
        error=ExecutionError(category=category, message="scripted failure", retryable=retryable),
    )


class ScriptedAdapter:
    def __init__(self, behaviour: Callable[[ExecutionContext], ExecutionResult]) -> None:
        self._behaviour = behaviour
        self.calls: list[ExecutionContext] = []

    async def execute(self, context: ExecutionContext) -> ExecutionResult:
        self.calls.append(context)
        return self._behaviour(context)


class ScriptedResolver:
    def __init__(self, adapter: EngineAdapter) -> None:
        self._adapter = adapter

    def resolve(self, engine: str) -> EngineAdapter:
        return self._adapter


class NoAdapterResolver:
    def resolve(self, engine: str) -> EngineAdapter:
        raise UnknownEngineError(engine)


@dataclass(frozen=True)
class Seeded:
    organization_id: uuid.UUID
    scraper_id: uuid.UUID
    job_id: uuid.UUID
    run_ids: list[uuid.UUID]


async def _seed(*, targets: int = 1) -> Seeded:
    suffix = uuid.uuid4().hex[:12]
    async with AsyncSessionLocal() as db:
        user = User(
            id=uuid.uuid4(),
            email=f"scrape-{suffix}@wdp-test-mail.com",
            password_hash="not-a-real-hash",
            name="Scrape Task Test",
        )
        org = Organization(id=uuid.uuid4(), name="Scrape Org", slug=f"scrape-org-{suffix}")
        db.add_all([user, org])
        await db.flush()
        project = Project(
            id=uuid.uuid4(),
            organization_id=org.id,
            name="P",
            slug=f"scrape-proj-{suffix}",
            created_by=user.id,
        )
        db.add(project)
        await db.flush()
        scraper = Scraper(
            id=uuid.uuid4(),
            project_id=project.id,
            name="S",
            slug=f"scrape-scraper-{suffix}",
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
            Target(id=uuid.uuid4(), scraper_id=scraper.id, url=f"https://example.test/{suffix}/{i}")
            for i in range(targets)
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
    return Seeded(org.id, scraper.id, result.job.id, result.run_ids)


async def _run(run_id: uuid.UUID) -> ScrapeRun:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(ScrapeRun).where(ScrapeRun.id == run_id))).scalar_one()


async def _job(job_id: uuid.UUID) -> Job:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(Job).where(Job.id == job_id))).scalar_one()


@pytest.mark.asyncio
async def test_dispatched_rows_start_queued() -> None:
    s = await _seed()
    run = await _run(s.run_ids[0])
    job = await _job(s.job_id)
    assert (run.status, run.started_at, run.attempt_number) == ("QUEUED", None, 1)
    assert (job.status, job.max_attempts) == ("QUEUED", 3)


@pytest.mark.asyncio
async def test_success_is_recorded_and_job_finalized() -> None:
    s = await _seed()
    adapter = ScriptedAdapter(lambda _c: ok_result())

    disposition = await execute_run(s.run_ids[0], resolver=ScriptedResolver(adapter))

    assert disposition is RunDisposition.SUCCEEDED
    run, job = await _run(s.run_ids[0]), await _job(s.job_id)
    assert run.status == "SUCCEEDED"
    assert run.started_at is not None and run.finished_at is not None
    assert run.http_status == 200
    assert run.safe_response_headers == {"content-type": "text/html"}  # Set-Cookie dropped
    assert job.status == "SUCCEEDED"
    assert job.started_at is not None and job.finished_at is not None
    # the adapter received exactly the context built from the database
    assert adapter.calls[0].execution_id == s.run_ids[0]
    assert adapter.calls[0].organization_id == s.organization_id


@pytest.mark.asyncio
async def test_classified_failure_is_recorded_and_job_failed() -> None:
    s = await _seed()
    adapter = ScriptedAdapter(lambda _c: fail_result(ErrorCategory.READ_TIMEOUT, True))

    disposition = await execute_run(s.run_ids[0], resolver=ScriptedResolver(adapter))

    assert disposition is RunDisposition.FAILED
    run, job = await _run(s.run_ids[0]), await _job(s.job_id)
    assert (run.status, run.error_category, run.error_retryable) == (
        "FAILED",
        "READ_TIMEOUT",
        True,
    )
    assert job.status == "FAILED"  # 5b records only; retry arrives in 5c


@pytest.mark.asyncio
async def test_redelivered_message_is_a_noop() -> None:
    s = await _seed()
    adapter = ScriptedAdapter(lambda _c: ok_result())
    resolver = ScriptedResolver(adapter)

    first = await execute_run(s.run_ids[0], resolver=resolver)
    second = await execute_run(s.run_ids[0], resolver=resolver)

    assert (first, second) == (RunDisposition.SUCCEEDED, RunDisposition.SKIPPED)
    assert len(adapter.calls) == 1


@pytest.mark.asyncio
async def test_concurrent_deliveries_execute_exactly_once() -> None:
    s = await _seed()

    def slow(_c: ExecutionContext) -> ExecutionResult:
        return ok_result()

    adapter = ScriptedAdapter(slow)
    resolver = ScriptedResolver(adapter)

    results = await asyncio.gather(
        *(execute_run(s.run_ids[0], resolver=resolver) for _ in range(5))
    )

    assert sorted(results).count(RunDisposition.SUCCEEDED) == 1
    assert results.count(RunDisposition.SKIPPED) == 4
    assert len(adapter.calls) == 1


@pytest.mark.asyncio
async def test_job_not_finalized_until_every_run_finished() -> None:
    s = await _seed(targets=2)
    resolver = ScriptedResolver(ScriptedAdapter(lambda _c: ok_result()))

    await execute_run(s.run_ids[0], resolver=resolver)
    mid = await _job(s.job_id)
    assert mid.status == "RUNNING" and mid.finished_at is None

    await execute_run(s.run_ids[1], resolver=resolver)
    done = await _job(s.job_id)
    assert done.status == "SUCCEEDED" and done.finished_at is not None


@pytest.mark.asyncio
async def test_one_failed_target_fails_the_job() -> None:
    s = await _seed(targets=2)
    outcomes = iter([ok_result(), fail_result(ErrorCategory.CONNECTION_FAILURE, True)])
    resolver = ScriptedResolver(ScriptedAdapter(lambda _c: next(outcomes)))

    await asyncio.gather(*(execute_run(r, resolver=resolver) for r in s.run_ids))

    assert (await _job(s.job_id)).status == "FAILED"


@pytest.mark.asyncio
async def test_unexpected_exception_becomes_internal_error_without_leaking_text() -> None:
    s = await _seed()

    def boom(_c: ExecutionContext) -> ExecutionResult:
        raise RuntimeError("secret-token-abc123 in the exception text")

    disposition = await execute_run(s.run_ids[0], resolver=ScriptedResolver(ScriptedAdapter(boom)))

    assert disposition is RunDisposition.FAILED
    run = await _run(s.run_ids[0])
    assert run.error_category == "INTERNAL_ERROR" and run.error_retryable is False
    assert run.error_message == "unexpected error: RuntimeError"
    assert "secret-token" not in (run.error_message or "")
    assert (await _job(s.job_id)).status == "FAILED"


@pytest.mark.asyncio
async def test_unknown_engine_is_internal_error() -> None:
    s = await _seed()
    await execute_run(s.run_ids[0], resolver=NoAdapterResolver())
    run = await _run(s.run_ids[0])
    assert (run.status, run.error_category, run.error_retryable) == (
        "FAILED",
        "INTERNAL_ERROR",
        False,
    )


@pytest.mark.asyncio
async def test_scraper_disabled_after_dispatch_fails_without_executing() -> None:
    s = await _seed()
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(Scraper).where(Scraper.id == s.scraper_id).values(status="DISABLED")
        )
        await db.commit()
    adapter = ScriptedAdapter(lambda _c: ok_result())

    disposition = await execute_run(s.run_ids[0], resolver=ScriptedResolver(adapter))

    assert disposition is RunDisposition.FAILED
    assert adapter.calls == []
    run = await _run(s.run_ids[0])
    assert (run.error_category, run.error_retryable) == ("VALIDATION_ERROR", False)
    assert (await _job(s.job_id)).status == "FAILED"


@pytest.mark.asyncio
async def test_unknown_run_id_is_dropped() -> None:
    adapter = ScriptedAdapter(lambda _c: ok_result())
    disposition = await execute_run(uuid.uuid4(), resolver=ScriptedResolver(adapter))
    assert disposition is RunDisposition.NOT_FOUND
    assert adapter.calls == []
