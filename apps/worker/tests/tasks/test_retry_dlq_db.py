"""Integration tests for retry, backoff scheduling, dead letters and
the sweeper (Phase 5c, ADR-013) — real PostgreSQL.

Engine adapters are SCRIPTED fakes injected through the resolver seam
(SSRF blocks loopback; no live websites, §79). The retry MESSAGE is
captured by a fake scheduler here; the real broker path is covered by
test_scrape_celery_e2e.py.

    docker compose up -d postgres redis
    uv run alembic -c migrations/alembic.ini upgrade head
    uv run pytest apps/worker/tests/tasks/test_retry_dlq_db.py -m integration -v
"""

import asyncio
import random
import uuid
from dataclasses import dataclass

import pytest
import pytest_asyncio
from app.core.database import AsyncSessionLocal
from app.models.dead_letter import DeadLetter
from app.models.job import Job
from app.models.organization import Organization
from app.models.project import Project
from app.models.scrape_run import ScrapeRun
from app.models.scraper import Scraper
from app.models.target import Target
from app.models.user import User
from app.services.dispatch_service import dispatch_job
from sqlalchemy import select, text
from worker.core.errors import ErrorCategory
from worker.core.execution import ExecutionContext, ExecutionError, ExecutionResult
from worker.core.retry import RetryPolicy
from worker.db.engine import worker_engine
from worker.db.writes import FinishKind, failure_result, finish_run
from worker.engines.base import EngineAdapter
from worker.tasks.maintenance import sweep
from worker.tasks.scrape import RunDisposition, execute_run

pytestmark = pytest.mark.integration


def ok_result() -> ExecutionResult:
    return ExecutionResult(
        success=True,
        engine="HTTP",
        final_url=None,
        http_status=200,
        content_type=None,
        response_size_bytes=1,
        duration_ms=1,
        safe_response_headers={},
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
        duration_ms=1,
        safe_response_headers={},
        error=ExecutionError(category=category, message="scripted failure", retryable=retryable),
    )


TRANSIENT = ErrorCategory.CONNECTION_FAILURE


class Script:
    """Adapter + resolver: returns the scripted results in order."""

    def __init__(self, *outcomes: ExecutionResult | Exception) -> None:
        self._outcomes = list(outcomes)
        self.calls = 0

    async def execute(self, context: ExecutionContext) -> ExecutionResult:
        outcome = self._outcomes[min(self.calls, len(self._outcomes) - 1)]
        self.calls += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def resolve(self, engine: str) -> EngineAdapter:
        return self


class Scheduler:
    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[uuid.UUID, float]] = []
        self._fail = fail

    def __call__(self, run_id: uuid.UUID, countdown: float) -> None:
        if self._fail:
            raise ConnectionError("broker down")
        self.calls.append((run_id, countdown))

    def ids(self) -> list[uuid.UUID]:
        return [r for r, _ in self.calls]


def policy() -> RetryPolicy:
    return RetryPolicy(base_seconds=30, cap_seconds=300, rng=random.Random(42))


@dataclass(frozen=True)
class Seeded:
    organization_id: uuid.UUID
    scraper_id: uuid.UUID
    job_id: uuid.UUID
    run_ids: list[uuid.UUID]


async def _seed(*, max_attempts: int = 3, targets: int = 1) -> Seeded:
    suffix = uuid.uuid4().hex[:12]
    async with AsyncSessionLocal() as db:
        user = User(
            id=uuid.uuid4(),
            email=f"retry-{suffix}@wdp-test-mail.com",
            password_hash="not-a-real-hash",
            name="Retry Test",
        )
        org = Organization(id=uuid.uuid4(), name="Retry Org", slug=f"retry-org-{suffix}")
        db.add_all([user, org])
        await db.flush()
        project = Project(
            id=uuid.uuid4(),
            organization_id=org.id,
            name="P",
            slug=f"retry-proj-{suffix}",
            created_by=user.id,
        )
        db.add(project)
        await db.flush()
        scraper = Scraper(
            id=uuid.uuid4(),
            project_id=project.id,
            name="S",
            slug=f"retry-scraper-{suffix}",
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
            max_attempts=max_attempts,
        )
        await db.commit()
    return Seeded(org.id, scraper.id, result.job.id, result.run_ids)


async def _runs(job_id: uuid.UUID) -> list[ScrapeRun]:
    async with AsyncSessionLocal() as db:
        rows = await db.execute(
            select(ScrapeRun).where(ScrapeRun.job_id == job_id).order_by(ScrapeRun.attempt_number)
        )
        return list(rows.scalars().all())


async def _job(job_id: uuid.UUID) -> Job:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(Job).where(Job.id == job_id))).scalar_one()


async def _dead_letters(job_id: uuid.UUID) -> list[DeadLetter]:
    async with AsyncSessionLocal() as db:
        rows = await db.execute(select(DeadLetter).where(DeadLetter.job_id == job_id))
        return list(rows.scalars().all())


async def _go(run_id: uuid.UUID, script: Script, sched: Scheduler) -> RunDisposition:
    return await execute_run(run_id, resolver=script, policy=policy(), schedule=sched)


async def _make_stale_running(run_id: uuid.UUID, job_id: uuid.UUID, age: str = "2 hours") -> None:
    """Simulate a worker that claimed the run and then died."""
    async with AsyncSessionLocal() as db:
        await db.execute(
            text(
                "UPDATE scrape_runs SET status='RUNNING', "
                f"started_at = now() - interval '{age}' WHERE id = :id"
            ),
            {"id": run_id},
        )
        await db.execute(
            text("UPDATE jobs SET status='RUNNING', started_at=now() WHERE id = :id"),
            {"id": job_id},
        )
        await db.commit()


@pytest_asyncio.fixture(loop_scope="session", autouse=True)
async def _park_foreign_stale_running_runs() -> None:
    """sweep() reclaims only the OLDEST 100 stale RUNNING runs per pass. Runs
    left behind by earlier tests or sessions pile up in a long-lived development
    database and crowd a test's own stale run out of that window. Before each
    test, re-date every pre-existing stale RUNNING run to "now" so a test sees
    only the data it creates itself. Runs before the test body, so it never
    touches the test's own runs. Fresh databases (CI) are unaffected."""
    async with AsyncSessionLocal() as db:
        await db.execute(
            text(
                "UPDATE scrape_runs SET started_at = now() "
                "WHERE status = 'RUNNING' AND started_at < now() - interval '5 minutes'"
            )
        )
        await db.commit()


# --- retry -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transient_failures_retry_then_succeed() -> None:
    s = await _seed(max_attempts=3)
    script = Script(fail_result(TRANSIENT, True), fail_result(TRANSIENT, True), ok_result())
    sched = Scheduler()

    first = await _go(s.run_ids[0], script, sched)
    assert first is RunDisposition.RETRY_SCHEDULED
    retry_1, delay_1 = sched.calls[0]
    assert 0 <= delay_1 <= 30  # ceiling after attempt 1
    mid = await _job(s.job_id)
    assert mid.status == "RUNNING" and mid.finished_at is None  # job stays open

    second = await _go(retry_1, script, sched)
    assert second is RunDisposition.RETRY_SCHEDULED
    retry_2, delay_2 = sched.calls[1]
    assert 0 <= delay_2 <= 60  # ceiling after attempt 2

    third = await _go(retry_2, script, sched)
    assert third is RunDisposition.SUCCEEDED

    runs = await _runs(s.job_id)
    assert [(r.attempt_number, r.status) for r in runs] == [
        (1, "FAILED"),
        (2, "FAILED"),
        (3, "SUCCEEDED"),
    ]
    assert runs[0].not_before is None
    assert runs[1].not_before is not None and runs[2].not_before is not None
    assert (await _job(s.job_id)).status == "SUCCEEDED"
    assert await _dead_letters(s.job_id) == []
    assert script.calls == 3


@pytest.mark.asyncio
async def test_retry_run_is_a_new_row_for_the_same_target_and_job() -> None:
    s = await _seed()
    sched = Scheduler()
    await _go(s.run_ids[0], Script(fail_result(TRANSIENT, True)), sched)

    runs = await _runs(s.job_id)
    assert len(runs) == 2
    assert runs[1].id != runs[0].id and runs[1].id == sched.calls[0][0]
    assert (runs[1].target_id, runs[1].target_url, runs[1].organization_id) == (
        runs[0].target_id,
        runs[0].target_url,
        runs[0].organization_id,
    )
    assert (runs[1].status, runs[1].started_at, runs[1].finished_at) == ("QUEUED", None, None)
    assert runs[0].status == "FAILED"  # the failed attempt is never overwritten


@pytest.mark.asyncio
async def test_exhausted_retries_end_in_the_dead_letter_queue() -> None:
    s = await _seed(max_attempts=2)
    script = Script(fail_result(TRANSIENT, True))
    sched = Scheduler()

    await _go(s.run_ids[0], script, sched)
    final = await _go(sched.calls[0][0], script, sched)

    assert final is RunDisposition.FAILED
    assert len(sched.calls) == 1  # no third attempt scheduled
    assert len(await _runs(s.job_id)) == 2
    letters = await _dead_letters(s.job_id)
    assert len(letters) == 1
    dl = letters[0]
    assert (dl.attempts, dl.error_category, dl.organization_id) == (
        2,
        "CONNECTION_FAILURE",
        s.organization_id,
    )
    assert dl.first_failed_at is not None and dl.first_failed_at <= dl.last_failed_at
    assert dl.run_id == sched.calls[0][0] and dl.scraper_id == s.scraper_id
    assert dl.traceback is None  # only INTERNAL_ERROR carries one
    assert (await _job(s.job_id)).status == "FAILED"


@pytest.mark.asyncio
async def test_permanent_failure_goes_straight_to_dlq_without_retry() -> None:
    s = await _seed(max_attempts=5)
    sched = Scheduler()

    result = await _go(s.run_ids[0], Script(fail_result(ErrorCategory.SSRF_BLOCKED, False)), sched)

    assert result is RunDisposition.FAILED
    assert sched.calls == []
    assert len(await _runs(s.job_id)) == 1
    letters = await _dead_letters(s.job_id)
    assert [(d.attempts, d.error_category) for d in letters] == [(1, "SSRF_BLOCKED")]
    assert (await _job(s.job_id)).status == "FAILED"


@pytest.mark.asyncio
async def test_budget_of_one_means_a_retryable_failure_is_dead_lettered() -> None:
    s = await _seed(max_attempts=1)
    sched = Scheduler()
    result = await _go(s.run_ids[0], Script(fail_result(TRANSIENT, True)), sched)
    assert result is RunDisposition.FAILED and sched.calls == []
    assert len(await _dead_letters(s.job_id)) == 1


@pytest.mark.asyncio
async def test_job_with_two_targets_waits_for_the_retrying_one() -> None:
    s = await _seed(targets=2)
    sched = Scheduler()
    await _go(s.run_ids[0], Script(ok_result()), sched)
    await _go(s.run_ids[1], Script(fail_result(TRANSIENT, True)), sched)

    assert (await _job(s.job_id)).status == "RUNNING"  # one target is retrying

    await _go(sched.calls[0][0], Script(ok_result()), sched)
    assert (await _job(s.job_id)).status == "SUCCEEDED"  # latest attempt per target succeeded


@pytest.mark.asyncio
async def test_publish_failure_after_commit_leaves_the_retry_queued() -> None:
    s = await _seed()
    result = await _go(s.run_ids[0], Script(fail_result(TRANSIENT, True)), Scheduler(fail=True))

    assert result is RunDisposition.RETRY_SCHEDULED  # the DB state is what matters
    runs = await _runs(s.job_id)
    assert [r.status for r in runs] == ["FAILED", "QUEUED"]  # recoverable by the sweeper


# --- dead letter content -----------------------------------------------------


@pytest.mark.asyncio
async def test_internal_error_dead_letter_has_frames_but_never_the_exception_text() -> None:
    s = await _seed()
    secret = "secret-" + "token-abc123"

    def boom() -> Exception:
        return RuntimeError(secret)

    await _go(s.run_ids[0], Script(boom()), Scheduler())

    dl = (await _dead_letters(s.job_id))[0]
    assert dl.error_category == "INTERNAL_ERROR"
    assert dl.error_message == "unexpected error: RuntimeError"
    assert dl.traceback is not None and dl.traceback.endswith("RuntimeError")
    assert secret not in dl.traceback and secret not in dl.error_message
    assert len(dl.traceback) <= 4000


@pytest.mark.asyncio
async def test_recording_a_finished_run_again_is_a_noop_and_does_not_duplicate_the_dlq_row() -> (
    None
):
    s = await _seed()
    await _go(s.run_ids[0], Script(fail_result(ErrorCategory.PARSER_FAILURE, False)), Scheduler())

    async with worker_engine() as engine, engine.begin() as conn:
        again = await finish_run(
            conn,
            s.run_ids[0],
            fail_result(ErrorCategory.PARSER_FAILURE, False),
            policy=policy(),
        )

    assert again.kind is FinishKind.ALREADY_RECORDED
    assert len(await _dead_letters(s.job_id)) == 1


@pytest.mark.asyncio
async def test_dead_letters_are_tenant_scoped() -> None:
    a = await _seed()
    b = await _seed()
    await _go(a.run_ids[0], Script(fail_result(ErrorCategory.PARSER_FAILURE, False)), Scheduler())

    async with AsyncSessionLocal() as db:
        own = await db.scalars(
            select(DeadLetter).where(DeadLetter.organization_id == a.organization_id)
        )
        other = await db.scalars(
            select(DeadLetter).where(DeadLetter.organization_id == b.organization_id)
        )
        assert len(list(own.all())) >= 1
        assert list(other.all()) == []


# --- sweeper -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_sweep_fails_an_abandoned_running_run_and_schedules_its_retry() -> None:
    s = await _seed()
    await _make_stale_running(s.run_ids[0], s.job_id)
    sched = Scheduler()

    result = await sweep(policy=policy(), schedule=sched)

    assert result.reclaimed >= 1 and result.retries_scheduled >= 1
    runs = await _runs(s.job_id)
    assert (runs[0].status, runs[0].error_category, runs[0].error_retryable) == (
        "FAILED",
        "READ_TIMEOUT",
        True,
    )
    assert (runs[1].attempt_number, runs[1].status) == (2, "QUEUED")
    assert runs[1].id in sched.ids()


@pytest.mark.asyncio
async def test_sweep_leaves_a_recent_running_run_alone() -> None:
    s = await _seed()
    await _make_stale_running(s.run_ids[0], s.job_id, age="10 seconds")

    await sweep(policy=policy(), schedule=Scheduler())

    assert (await _runs(s.job_id))[0].status == "RUNNING"


@pytest.mark.asyncio
async def test_sweep_dead_letters_an_abandoned_run_with_no_attempts_left() -> None:
    s = await _seed(max_attempts=1)
    await _make_stale_running(s.run_ids[0], s.job_id)

    result = await sweep(policy=policy(), schedule=Scheduler())

    assert result.dead_lettered >= 1
    assert [d.run_id for d in await _dead_letters(s.job_id)] == [s.run_ids[0]]
    assert (await _job(s.job_id)).status == "FAILED"


async def _defuse_other_stale_queued_runs(keep: uuid.UUID) -> None:
    """The sweeper republishes only the OLDEST 100 stale QUEUED runs per pass.
    Other tests (and earlier sessions) leave never-executed QUEUED runs behind;
    on a long-lived development database they crowd this test's own stale run
    out of that window. Re-date every other stale QUEUED run to "now" so this
    test sees only its own data. Fresh databases (CI) are unaffected."""
    async with AsyncSessionLocal() as db:
        await db.execute(
            text(
                "UPDATE scrape_runs SET created_at = now(), "
                "not_before = CASE WHEN not_before IS NULL THEN NULL ELSE now() END "
                "WHERE status = 'QUEUED' AND id <> :keep "
                "AND coalesce(not_before, created_at) < now() - interval '5 minutes'"
            ),
            {"keep": keep},
        )
        await db.commit()


@pytest.mark.asyncio
async def test_sweep_republishes_stale_queued_runs_but_not_pending_retries() -> None:
    stale = await _seed()
    async with AsyncSessionLocal() as db:
        await db.execute(
            text("UPDATE scrape_runs SET created_at = now() - interval '1 hour' WHERE id = :id"),
            {"id": stale.run_ids[0]},
        )
        await db.commit()

    await _defuse_other_stale_queued_runs(stale.run_ids[0])

    retrying = await _seed()
    await _go(retrying.run_ids[0], Script(fail_result(TRANSIENT, True)), Scheduler())
    pending_retry = (await _runs(retrying.job_id))[1].id  # not_before is in the near future

    sched = Scheduler()
    result = await sweep(policy=policy(), schedule=sched)

    assert stale.run_ids[0] in sched.ids()
    assert pending_retry not in sched.ids()
    assert result.republished >= 1
    assert (await _runs(stale.job_id))[0].status == "QUEUED"  # republishing changes no state


@pytest.mark.asyncio
async def test_concurrent_sweeps_reclaim_a_run_exactly_once() -> None:
    s = await _seed()
    await _make_stale_running(s.run_ids[0], s.job_id)

    await asyncio.gather(
        sweep(policy=policy(), schedule=Scheduler()),
        sweep(policy=policy(), schedule=Scheduler()),
    )

    runs = await _runs(s.job_id)
    assert [(r.attempt_number, r.status) for r in runs] == [(1, "FAILED"), (2, "QUEUED")]


@pytest.mark.asyncio
async def test_a_redelivered_message_for_a_reclaimed_run_does_nothing() -> None:
    s = await _seed()
    await _make_stale_running(s.run_ids[0], s.job_id)
    await sweep(policy=policy(), schedule=Scheduler())
    script = Script(ok_result())

    result = await _go(s.run_ids[0], script, Scheduler())  # the original message returns

    assert result is RunDisposition.SKIPPED and script.calls == 0


async def _set_run_org(run_id: uuid.UUID, org_id: uuid.UUID) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(
            text("UPDATE scrape_runs SET organization_id = :org WHERE id = :id"),
            {"org": org_id, "id": run_id},
        )
        await db.commit()


@pytest.mark.asyncio
async def test_sweep_fails_a_run_with_inconsistent_ownership_without_dlq_or_retry() -> None:
    mine, other = await _seed(), await _seed()
    await _set_run_org(mine.run_ids[0], other.organization_id)  # run claims another tenant
    await _make_stale_running(mine.run_ids[0], mine.job_id)
    sched = Scheduler()

    await sweep(policy=policy(), schedule=sched)  # must not raise

    runs = await _runs(mine.job_id)
    assert len(runs) == 1 and runs[0].status == "FAILED"  # recorded, nothing else
    assert mine.run_ids[0] not in sched.ids()
    assert await _dead_letters(mine.job_id) == []
    assert await _dead_letters(other.job_id) == []  # nothing leaks into the other tenant
    assert (await _job(mine.job_id)).status == "RUNNING"  # job not finalized on untrusted data


@pytest.mark.asyncio
async def test_task_path_with_inconsistent_ownership_fails_cleanly() -> None:
    mine, other = await _seed(), await _seed()
    await _set_run_org(mine.run_ids[0], other.organization_id)
    script, sched = Script(ok_result()), Scheduler()

    result = await _go(mine.run_ids[0], script, sched)

    assert result is RunDisposition.FAILED
    assert script.calls == 0 and sched.calls == []
    run = (await _runs(mine.job_id))[0]
    assert (run.status, run.error_category, run.error_retryable) == (
        "FAILED",
        "INTERNAL_ERROR",
        False,
    )
    assert await _dead_letters(mine.job_id) == [] and await _dead_letters(other.job_id) == []


def test_failure_result_helper_builds_a_consistent_failed_result() -> None:
    r = failure_result(
        engine="HTTP", category=ErrorCategory.READ_TIMEOUT, message="m", retryable=True
    )
    assert r.success is False and r.error is not None and r.error.retryable is True
