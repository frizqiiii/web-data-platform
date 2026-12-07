"""Worker write path (Phase 5b, ADR-012).

Every state change is a compare-and-set `UPDATE ... WHERE status = <expected>`
so that two workers (or one redelivered message) can never both win:

* `claim_run`   QUEUED  -> RUNNING   (also moves the job QUEUED -> RUNNING)
* `record_outcome` RUNNING -> SUCCEEDED | FAILED
* `try_finalize_job` RUNNING -> SUCCEEDED | FAILED, only when no run of
  the job is still QUEUED or RUNNING.
* `finish_run` (Phase 5c, ADR-013) = record the outcome, then in the SAME
  transaction either insert a new QUEUED retry run, or insert a
  dead_letters row (terminal failure), and finalize the job when nothing
  is left in flight.

The worker inserts only retry runs and dead letters; it never deletes.

Duplicated on purpose (ADR-011, no `app.*` import), drift-tested in
apps/api/tests/unit/test_worker_db_drift.py: header allowlist, length
caps, `derive_job_status` and the status literals.
"""

import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from worker.core.errors import ErrorCategory
from worker.core.execution import ExecutionError, ExecutionResult
from worker.core.retry import RetryPolicy, should_retry
from worker.db.tables import (
    JOB_STATUS_FAILED,
    JOB_STATUS_QUEUED,
    JOB_STATUS_RUNNING,
    JOB_STATUS_SUCCEEDED,
    RUN_STATUS_FAILED,
    RUN_STATUS_QUEUED,
    RUN_STATUS_RUNNING,
    RUN_STATUS_SUCCEEDED,
    dead_letters,
    jobs,
    scrape_runs,
)

SAFE_RESPONSE_HEADER_NAMES = frozenset({"content-type", "content-length", "last-modified", "etag"})
MAX_HEADER_VALUE_LENGTH = 500
MAX_URL_LENGTH = 2048
MAX_CONTENT_TYPE_LENGTH = 255
MAX_ERROR_MESSAGE_LENGTH = 500
MAX_TRACEBACK_LENGTH = 4000  # same as app.models.dead_letter (drift-tested)

_UNFINISHED = (RUN_STATUS_QUEUED, RUN_STATUS_RUNNING)

# Hook run inside finish_run's transaction (after a successful outcome, or after
# ANY recorded outcome for `after_recorded`).
AfterSuccess = Callable[[AsyncConnection, "RunKey"], Awaitable[object]]


class ClaimOutcome(StrEnum):
    CLAIMED = "CLAIMED"
    NOT_QUEUED = "NOT_QUEUED"  # already claimed/finished: redelivery or duplicate message
    NOT_FOUND = "NOT_FOUND"


@dataclass(frozen=True)
class RunKey:
    """Identity of a run that was just written, needed to finalize its job."""

    run_id: uuid.UUID
    job_id: uuid.UUID
    organization_id: uuid.UUID


@dataclass(frozen=True)
class RecordedRun:
    """A run whose outcome was just written, with what retry/DLQ needs."""

    key: RunKey
    target_id: uuid.UUID | None
    target_url: str
    attempt_number: int
    engine: str


class FinishKind(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    DEAD_LETTERED = "DEAD_LETTERED"
    ALREADY_RECORDED = "ALREADY_RECORDED"
    # The run's organization does not match its job's. The failure is
    # recorded, but ownership cannot be trusted, so there is no retry, no
    # dead letter and no job finalization (ADR-004).
    FAILED_INCONSISTENT = "FAILED_INCONSISTENT"


@dataclass(frozen=True)
class FinishOutcome:
    kind: FinishKind
    retry_run_id: uuid.UUID | None = None
    retry_delay_seconds: float | None = None
    job_status: str | None = None  # set when this call finalized the job


@dataclass(frozen=True)
class RunSummary:
    run_id: uuid.UUID
    target_id: uuid.UUID | None
    attempt_number: int
    status: str


def _cap(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit]


def sanitize_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {
        name.lower(): _cap(value, MAX_HEADER_VALUE_LENGTH)
        for name, value in headers.items()
        if name.lower() in SAFE_RESPONSE_HEADER_NAMES
    }


def derive_job_status(runs: Sequence[RunSummary]) -> str:
    """Same rule as the API's `derive_job_status`: SUCCEEDED iff there is
    at least one run and the LATEST attempt of every target succeeded."""
    if any(r.status in _UNFINISHED for r in runs):
        raise ValueError("cannot derive a job status while runs are still QUEUED or RUNNING")
    if not runs:
        return JOB_STATUS_FAILED
    latest: dict[uuid.UUID, RunSummary] = {}
    for run in runs:
        key = run.target_id if run.target_id is not None else run.run_id
        current = latest.get(key)
        if current is None or run.attempt_number > current.attempt_number:
            latest[key] = run
    if all(r.status == RUN_STATUS_SUCCEEDED for r in latest.values()):
        return JOB_STATUS_SUCCEEDED
    return JOB_STATUS_FAILED


def failure_result(
    *, engine: str, category: ErrorCategory, message: str, retryable: bool
) -> ExecutionResult:
    """A classified failure that did not come from an engine (context
    could not be built, unexpected exception, ...)."""
    return ExecutionResult(
        success=False,
        engine=engine,
        final_url=None,
        http_status=None,
        content_type=None,
        response_size_bytes=None,
        duration_ms=0,
        safe_response_headers={},
        error=ExecutionError(category=category, message=message, retryable=retryable),
    )


async def claim_run(conn: AsyncConnection, run_id: uuid.UUID) -> tuple[ClaimOutcome, RunKey | None]:
    """Atomically move a QUEUED run to RUNNING. Exactly one caller can
    succeed per run, which makes a redelivered or duplicated message a
    harmless no-op (worker-level idempotency, ADR-012)."""
    result = await conn.execute(
        update(scrape_runs)
        .where(scrape_runs.c.id == run_id, scrape_runs.c.status == RUN_STATUS_QUEUED)
        .values(status=RUN_STATUS_RUNNING, started_at=func.now())
        .returning(scrape_runs.c.job_id, scrape_runs.c.organization_id)
    )
    row = result.first()
    if row is None:
        exists = await conn.scalar(select(scrape_runs.c.id).where(scrape_runs.c.id == run_id))
        return (ClaimOutcome.NOT_QUEUED if exists is not None else ClaimOutcome.NOT_FOUND), None
    key = RunKey(run_id=run_id, job_id=row.job_id, organization_id=row.organization_id)
    # First claim of a job moves it QUEUED -> RUNNING; later claims
    # (other targets, retries) match no row, which is fine.
    await conn.execute(
        update(jobs)
        .where(
            jobs.c.id == key.job_id,
            jobs.c.organization_id == key.organization_id,
            jobs.c.status == JOB_STATUS_QUEUED,
        )
        .values(status=JOB_STATUS_RUNNING, started_at=func.now())
    )
    return ClaimOutcome.CLAIMED, key


async def record_outcome(
    conn: AsyncConnection, run_id: uuid.UUID, result: ExecutionResult
) -> RecordedRun | None:
    """Persist the classified outcome of a RUNNING run. Returns None if
    the run was not RUNNING (someone else already recorded it)."""
    error = result.error
    if result.success:
        status = RUN_STATUS_SUCCEEDED
        category = message = retryable = None
    else:
        if error is None:  # pragma: no cover - ExecutionResult forbids it
            raise ValueError("a failed result must carry an error")
        status = RUN_STATUS_FAILED
        category = ErrorCategory(error.category).value
        message = _cap(error.message, MAX_ERROR_MESSAGE_LENGTH)
        retryable = error.retryable

    stmt = (
        update(scrape_runs)
        .where(scrape_runs.c.id == run_id, scrape_runs.c.status == RUN_STATUS_RUNNING)
        .values(
            status=status,
            final_url=_cap(result.final_url, MAX_URL_LENGTH) if result.final_url else None,
            http_status=result.http_status,
            content_type=(
                _cap(result.content_type, MAX_CONTENT_TYPE_LENGTH) if result.content_type else None
            ),
            response_size_bytes=result.response_size_bytes,
            duration_ms=result.duration_ms,
            safe_response_headers=sanitize_headers(result.safe_response_headers),
            error_category=category,
            error_message=message,
            error_retryable=retryable,
            finished_at=func.now(),
        )
        .returning(
            scrape_runs.c.job_id,
            scrape_runs.c.organization_id,
            scrape_runs.c.target_id,
            scrape_runs.c.target_url,
            scrape_runs.c.attempt_number,
            scrape_runs.c.engine,
        )
    )
    row = (await conn.execute(stmt)).first()
    if row is None:
        return None
    return RecordedRun(
        key=RunKey(run_id=run_id, job_id=row.job_id, organization_id=row.organization_id),
        target_id=row.target_id,
        target_url=row.target_url,
        attempt_number=row.attempt_number,
        engine=row.engine,
    )


async def try_finalize_job(conn: AsyncConnection, key: RunKey) -> str | None:
    """Finalize the job iff every run is finished. Returns the new job
    status, or None when the job is not finalizable yet (or already
    final). The job row is locked first, so concurrent last-finishers
    serialize: whichever sees all runs finished does the finalize."""
    job_status = await conn.scalar(
        select(jobs.c.status)
        .where(jobs.c.id == key.job_id, jobs.c.organization_id == key.organization_id)
        .with_for_update()
    )
    if job_status != JOB_STATUS_RUNNING:
        return None
    rows = await conn.execute(
        select(
            scrape_runs.c.id,
            scrape_runs.c.target_id,
            scrape_runs.c.attempt_number,
            scrape_runs.c.status,
        ).where(
            scrape_runs.c.job_id == key.job_id,
            scrape_runs.c.organization_id == key.organization_id,
        )
    )
    summaries = [
        RunSummary(
            run_id=r.id, target_id=r.target_id, attempt_number=r.attempt_number, status=r.status
        )
        for r in rows
    ]
    if any(s.status in _UNFINISHED for s in summaries):
        return None
    new_status = derive_job_status(summaries)
    await conn.execute(
        update(jobs)
        .where(jobs.c.id == key.job_id, jobs.c.status == JOB_STATUS_RUNNING)
        .values(status=new_status, finished_at=func.now())
    )
    return new_status


async def insert_retry_run(
    conn: AsyncConnection, failed: RecordedRun, *, delay_seconds: float
) -> uuid.UUID:
    """Insert the next attempt as a NEW QUEUED row (a retry never
    overwrites the failed attempt)."""
    if failed.target_id is None:
        raise ValueError("cannot retry a run whose target was deleted")
    new_id = uuid.uuid4()
    await conn.execute(
        insert(scrape_runs).values(
            id=new_id,
            job_id=failed.key.job_id,
            organization_id=failed.key.organization_id,
            target_id=failed.target_id,
            target_url=failed.target_url,
            attempt_number=failed.attempt_number + 1,
            status=RUN_STATUS_QUEUED,
            engine=failed.engine,
            not_before=datetime.now(UTC) + timedelta(seconds=delay_seconds),
        )
    )
    return new_id


async def insert_dead_letter(
    conn: AsyncConnection,
    failed: RecordedRun,
    result: ExecutionResult,
    *,
    task_id: str | None = None,
    traceback_text: str | None = None,
) -> bool:
    """Record a terminal failure. Idempotent on run_id; returns True if a
    row was inserted."""
    error = result.error
    if error is None:  # pragma: no cover - only failures are dead-lettered
        raise ValueError("only a failed result can be dead-lettered")
    scraper_id = await conn.scalar(
        select(jobs.c.scraper_id).where(
            jobs.c.id == failed.key.job_id, jobs.c.organization_id == failed.key.organization_id
        )
    )
    if scraper_id is None:
        raise ValueError("run's organization does not match its job's organization")
    first_failed_at = await conn.scalar(
        select(func.min(scrape_runs.c.finished_at)).where(
            scrape_runs.c.job_id == failed.key.job_id,
            scrape_runs.c.organization_id == failed.key.organization_id,
            scrape_runs.c.target_id == failed.target_id,
            scrape_runs.c.status == RUN_STATUS_FAILED,
        )
    )
    stmt = (
        pg_insert(dead_letters)
        .values(
            id=uuid.uuid4(),
            organization_id=failed.key.organization_id,
            job_id=failed.key.job_id,
            run_id=failed.key.run_id,
            scraper_id=scraper_id,
            target_id=failed.target_id,
            task_id=task_id,
            error_category=ErrorCategory(error.category).value,
            error_message=_cap(error.message, MAX_ERROR_MESSAGE_LENGTH),
            attempts=failed.attempt_number,
            first_failed_at=first_failed_at,
            last_failed_at=func.now(),
            traceback=_cap(traceback_text, MAX_TRACEBACK_LENGTH) if traceback_text else None,
        )
        .on_conflict_do_nothing(index_elements=[dead_letters.c.run_id])
    )
    result_proxy = await conn.execute(stmt)
    return bool(result_proxy.rowcount)


async def finish_run(
    conn: AsyncConnection,
    run_id: uuid.UUID,
    result: ExecutionResult,
    *,
    policy: RetryPolicy,
    task_id: str | None = None,
    traceback_text: str | None = None,
    after_success: AfterSuccess | None = None,
    after_recorded: AfterSuccess | None = None,
) -> FinishOutcome:
    """Record the outcome and decide what happens next, atomically (the
    caller supplies one transaction):

    * success                      -> finalize the job if nothing is in flight
    * retryable + attempts left    -> insert a QUEUED retry run (job stays open)
    * otherwise (terminal failure) -> dead letter, then finalize the job

    The caller schedules the retry message AFTER commit.

    `after_success` (Phase 7, ADR-016) runs inside the same transaction, only
    when THIS call moved the run RUNNING -> SUCCEEDED, and before the job is
    finalized. If it raises, the whole transaction (including the run's
    SUCCEEDED status) rolls back, so a run is never SUCCEEDED without the
    output it promised.

    `after_recorded` (Phase 8, ADR-018) is the same idea for work that must
    commit with the run whatever its outcome (marking the raw document
    AVAILABLE, also for a failed run). It runs first, only when this call
    recorded the outcome, and a failure rolls back the whole transaction.
    """
    recorded = await record_outcome(conn, run_id, result)
    if recorded is None:
        return FinishOutcome(FinishKind.ALREADY_RECORDED)
    if after_recorded is not None:
        await after_recorded(conn, recorded.key)

    if result.success:
        if after_success is not None:
            await after_success(conn, recorded.key)
        status = await try_finalize_job(conn, recorded.key)
        return FinishOutcome(FinishKind.SUCCEEDED, job_status=status)

    error = result.error
    if error is None:  # pragma: no cover - ExecutionResult forbids it
        raise ValueError("a failed result must carry an error")
    max_attempts = await conn.scalar(
        select(jobs.c.max_attempts).where(
            jobs.c.id == recorded.key.job_id,
            jobs.c.organization_id == recorded.key.organization_id,
        )
    )
    if max_attempts is None:
        return FinishOutcome(FinishKind.FAILED_INCONSISTENT)
    if recorded.target_id is not None and should_retry(
        retryable=error.retryable,
        attempt_number=recorded.attempt_number,
        max_attempts=max_attempts,
    ):
        delay = policy.delay_seconds(recorded.attempt_number)
        retry_id = await insert_retry_run(conn, recorded, delay_seconds=delay)
        return FinishOutcome(
            FinishKind.RETRY_SCHEDULED, retry_run_id=retry_id, retry_delay_seconds=delay
        )

    await insert_dead_letter(conn, recorded, result, task_id=task_id, traceback_text=traceback_text)
    status = await try_finalize_job(conn, recorded.key)
    return FinishOutcome(FinishKind.DEAD_LETTERED, job_status=status)
