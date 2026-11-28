"""The scrape task (Phase 5b, ADR-012).

The message carries ONLY a `scrape_runs.id` (§26: IDs, not payloads).
Everything else is read from the database, so a stale or forged message
cannot change what is executed or for whom.

Flow for one message:

1. CLAIM    compare-and-set QUEUED -> RUNNING. If it loses (redelivery,
            duplicate message, run already finished) the task is a no-op.
2. CONTEXT  build the immutable `ExecutionContext` (5a). A failure is
            recorded as a FAILED, non-retryable run.
3. EXECUTE  resolve the engine adapter and run it. Engines return
            classified results; an unexpected exception is recorded as
            INTERNAL_ERROR (never retryable) with only the exception
            TYPE in the message, not its text.
4. RECORD   write the outcome and, in the same transaction, finalize
            the job if this was its last unfinished run.

5b records failures but does not retry them; retry/backoff/DLQ is 5c.
A worker killed between steps 1 and 4 leaves a RUNNING row; reclaiming
stale RUNNING rows is 5c (tracked gap).
"""

import asyncio
import uuid
from enum import StrEnum
from typing import Protocol

import structlog
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.ext.asyncio import AsyncEngine

from worker.core.dispatch import (
    SCRAPE_HARD_TIME_LIMIT_SECONDS,
    SCRAPE_SOFT_TIME_LIMIT_SECONDS,
    SCRAPE_TARGET_TASK_NAME,
)
from worker.core.errors import ErrorCategory
from worker.core.execution import ExecutionResult
from worker.db.context_builder import (
    ContextBuildError,
    ContextInconsistent,
    RunNotFound,
    ScraperNotActive,
    ScraperVersionMismatch,
    TargetUnavailable,
    build_execution_context,
)
from worker.db.engine import worker_engine
from worker.db.writes import (
    ClaimOutcome,
    RunKey,
    claim_run,
    failure_result,
    record_outcome,
    try_finalize_job,
)
from worker.engines.base import EngineAdapter
from worker.engines.resolver import EngineResolver, UnknownEngineError
from worker.main import app

log = structlog.get_logger("worker.tasks.scrape")


class RunDisposition(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"  # not QUEUED any more: redelivery / duplicate
    NOT_FOUND = "NOT_FOUND"


class AdapterResolver(Protocol):
    def resolve(self, engine: str) -> EngineAdapter: ...


def build_engine_resolver() -> AdapterResolver:
    """Module-level seam: tests monkeypatch this to inject scripted
    engine adapters (SSRF protection blocks loopback, and no test may
    hit a live website, §79)."""
    return EngineResolver()


async def _record(engine: AsyncEngine, key: RunKey, result: ExecutionResult) -> bool:
    async with engine.begin() as conn:
        written = await record_outcome(conn, key.run_id, result)
        if written is None:
            return False
        await try_finalize_job(conn, written)
        return True


def _context_failure(exc: ContextBuildError) -> tuple[ErrorCategory, str]:
    # Messages are fixed text (plus the integer versions for a mismatch),
    # never interpolated row contents.
    if isinstance(exc, ContextInconsistent):
        return ErrorCategory.INTERNAL_ERROR, "run failed tenant/ownership consistency checks"
    if isinstance(exc, ScraperVersionMismatch):
        return ErrorCategory.VALIDATION_ERROR, str(exc)
    if isinstance(exc, TargetUnavailable):
        return ErrorCategory.VALIDATION_ERROR, "target was deleted or disabled before execution"
    if isinstance(exc, ScraperNotActive):
        return ErrorCategory.VALIDATION_ERROR, "scraper was not active at execution time"
    return ErrorCategory.INTERNAL_ERROR, "could not build execution context"


async def execute_run(
    run_id: uuid.UUID,
    *,
    resolver: AdapterResolver,
    database_url: str | None = None,
) -> RunDisposition:
    async with worker_engine(database_url) as engine:
        async with engine.begin() as conn:
            outcome, key = await claim_run(conn, run_id)
        if outcome is ClaimOutcome.NOT_FOUND:
            log.warning("scrape_run_not_found", run_id=str(run_id))
            return RunDisposition.NOT_FOUND
        if outcome is ClaimOutcome.NOT_QUEUED or key is None:
            log.info("scrape_run_skipped", run_id=str(run_id), reason="not_queued")
            return RunDisposition.SKIPPED

        engine_name = "HTTP"  # replaced as soon as the context is known
        try:
            async with engine.connect() as conn:
                context = await build_execution_context(conn, run_id)
            engine_name = context.engine
            result = await resolver.resolve(context.engine).execute(context)
        except RunNotFound:  # pragma: no cover - claim just succeeded; FK guarantees the row
            log.error("scrape_run_vanished", run_id=str(run_id))
            return RunDisposition.NOT_FOUND
        except ContextBuildError as exc:
            category, message = _context_failure(exc)
            log.warning("scrape_context_failed", run_id=str(run_id), category=category.value)
            result = failure_result(
                engine=engine_name, category=category, message=message, retryable=False
            )
        except UnknownEngineError:
            log.error("scrape_unknown_engine", run_id=str(run_id))
            result = failure_result(
                engine=engine_name,
                category=ErrorCategory.INTERNAL_ERROR,
                message="no engine adapter registered for this scraper's engine",
                retryable=False,
            )
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:
            log.exception("scrape_unexpected_error", run_id=str(run_id))
            result = failure_result(
                engine=engine_name,
                category=ErrorCategory.INTERNAL_ERROR,
                message=f"unexpected error: {type(exc).__name__}",
                retryable=False,
            )

        await _record(engine, key, result)
        log.info(
            "scrape_run_finished",
            run_id=str(run_id),
            success=result.success,
            category=result.error.category.value if result.error else None,
        )
        return RunDisposition.SUCCEEDED if result.success else RunDisposition.FAILED


async def _record_soft_timeout(run_id: uuid.UUID, database_url: str | None = None) -> None:
    async with worker_engine(database_url) as engine:
        result = failure_result(
            engine="HTTP",
            category=ErrorCategory.READ_TIMEOUT,
            message="task exceeded its time limit",
            retryable=True,
        )
        async with engine.begin() as conn:
            written = await record_outcome(conn, run_id, result)
            if written is not None:
                await try_finalize_job(conn, written)


@app.task(
    name=SCRAPE_TARGET_TASK_NAME,
    acks_late=True,
    soft_time_limit=SCRAPE_SOFT_TIME_LIMIT_SECONDS,
    time_limit=SCRAPE_HARD_TIME_LIMIT_SECONDS,
)
def scrape_target(run_id: str) -> str:
    try:
        parsed = uuid.UUID(run_id)
    except (ValueError, AttributeError, TypeError):
        log.error("scrape_invalid_run_id")
        return "INVALID"
    try:
        disposition = asyncio.run(execute_run(parsed, resolver=build_engine_resolver()))
    except SoftTimeLimitExceeded:
        # UNVERIFIED: behaviour under a real prefork pool is not tested
        # (the test worker uses the solo pool). Best effort: mark the
        # still-RUNNING run failed so it does not sit RUNNING forever.
        log.error("scrape_soft_time_limit", run_id=run_id)
        asyncio.run(_record_soft_timeout(parsed))
        return RunDisposition.FAILED.value
    return disposition.value
