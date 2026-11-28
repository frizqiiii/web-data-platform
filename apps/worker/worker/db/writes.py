"""Worker write path (Phase 5b, ADR-012).

Every state change is a compare-and-set `UPDATE ... WHERE status = <expected>`
so that two workers (or one redelivered message) can never both win:

* `claim_run`   QUEUED  -> RUNNING   (also moves the job QUEUED -> RUNNING)
* `record_outcome` RUNNING -> SUCCEEDED | FAILED
* `try_finalize_job` RUNNING -> SUCCEEDED | FAILED, only when no run of
  the job is still QUEUED or RUNNING.

The worker never inserts or deletes rows here. Retry rows (new QUEUED
attempts) arrive in Phase 5c.

Duplicated on purpose (ADR-011, no `app.*` import), drift-tested in
apps/api/tests/unit/test_worker_db_drift.py: header allowlist, length
caps, `derive_job_status` and the status literals.
"""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from worker.core.errors import ErrorCategory
from worker.core.execution import ExecutionError, ExecutionResult
from worker.db.tables import (
    JOB_STATUS_FAILED,
    JOB_STATUS_QUEUED,
    JOB_STATUS_RUNNING,
    JOB_STATUS_SUCCEEDED,
    RUN_STATUS_FAILED,
    RUN_STATUS_QUEUED,
    RUN_STATUS_RUNNING,
    RUN_STATUS_SUCCEEDED,
    jobs,
    scrape_runs,
)

SAFE_RESPONSE_HEADER_NAMES = frozenset({"content-type", "content-length", "last-modified", "etag"})
MAX_HEADER_VALUE_LENGTH = 500
MAX_URL_LENGTH = 2048
MAX_CONTENT_TYPE_LENGTH = 255
MAX_ERROR_MESSAGE_LENGTH = 500

_UNFINISHED = (RUN_STATUS_QUEUED, RUN_STATUS_RUNNING)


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
) -> RunKey | None:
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
        .returning(scrape_runs.c.job_id, scrape_runs.c.organization_id)
    )
    row = (await conn.execute(stmt)).first()
    if row is None:
        return None
    return RunKey(run_id=run_id, job_id=row.job_id, organization_id=row.organization_id)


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
