"""The scrape task (Phase 5b ADR-012, retry/DLQ Phase 5c ADR-013).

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
3b. EXTRACT (Phase 7, ADR-016) if the scraper has extraction rules and the
            fetch succeeded: run the pure pipeline over the in-memory body
            (`worker.processors.extraction`). A document that cannot be
            processed fails the run (PARSER_FAILURE, non-retryable).
3c. CAPTURE (Phase 8, ADR-018) if the scraper's `configuration.storage`
            policy wants the raw document for this outcome: PENDING row,
            upload, and later (in step 4) AVAILABLE. A storage failure fails
            a run that would have succeeded; it never masks an earlier failure.
4. FINISH   `finish_run` in ONE transaction: record the outcome, store the
            extracted records / validation failures / run summary (so a
            run is SUCCEEDED only together with its output), then either
            insert a QUEUED retry run (retryable, attempts left), or insert
            a dead letter (terminal failure) and finalize the job when
            nothing is in flight.
5. SCHEDULE after commit, a retry message is sent with a `countdown`
            (full-jitter backoff). If sending fails the retry run stays
            QUEUED and the sweeper republishes it.

A worker killed between steps 1 and 4 leaves a RUNNING row; the sweeper
(`worker.tasks.maintenance`) fails it as READ_TIMEOUT (retryable) after
`stale_running_seconds`.
"""

import asyncio
import functools
import traceback as traceback_module
import uuid
from collections.abc import Callable
from dataclasses import replace
from enum import StrEnum
from typing import Protocol

import structlog
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.ext.asyncio import AsyncEngine

from worker.core.config import get_worker_settings
from worker.core.dispatch import (
    QUEUE_SCRAPE_DEFAULT,
    SCRAPE_HARD_TIME_LIMIT_SECONDS,
    SCRAPE_SOFT_TIME_LIMIT_SECONDS,
    SCRAPE_TARGET_TASK_NAME,
)
from worker.core.errors import ErrorCategory
from worker.core.execution import ExecutionContext, ExecutionError, ExecutionResult
from worker.core.retry import RetryPolicy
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
from worker.db.extraction import (
    DatasetChanged,
    ExtractionStoreFailed,
    PreparedExtraction,
    store_extraction,
)
from worker.db.raw_documents import mark_available
from worker.db.writes import (
    ClaimOutcome,
    FinishKind,
    FinishOutcome,
    claim_run,
    failure_result,
    finish_run,
)
from worker.engines.base import EngineAdapter
from worker.engines.resolver import EngineResolver, UnknownEngineError
from worker.main import app
from worker.processors.capture import CapturedDocument, CaptureFailure, capture_raw_document
from worker.processors.capture_policy import parse_storage_policy, resolve_retention_days
from worker.processors.extraction import prepare_extraction, wants_extraction
from worker.storage_runtime import build_object_store

log = structlog.get_logger("worker.tasks.scrape")

# (run_id, countdown_seconds) -> None. Sends a scrape message.
Scheduler = Callable[[uuid.UUID, float], None]


class RunDisposition(StrEnum):
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"  # terminal failure (dead-lettered)
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    SKIPPED = "SKIPPED"  # not QUEUED any more: redelivery / duplicate
    NOT_FOUND = "NOT_FOUND"


class AdapterResolver(Protocol):
    def resolve(self, engine: str) -> EngineAdapter: ...


def build_engine_resolver() -> AdapterResolver:
    """Module-level seam: tests monkeypatch this to inject scripted
    engine adapters (SSRF protection blocks loopback, and no test may
    hit a live website, §79)."""
    return EngineResolver()


def build_retry_policy() -> RetryPolicy:
    """Module-level seam (tests shrink the backoff)."""
    return RetryPolicy.from_settings()


def schedule_scrape(run_id: uuid.UUID, countdown: float) -> None:
    """Send one scrape message, delayed by `countdown` seconds."""
    scrape_target.apply_async(
        args=[str(run_id)], countdown=max(0.0, countdown), queue=QUEUE_SCRAPE_DEFAULT
    )


def safe_traceback(exc: BaseException) -> str:
    """Frames only plus the exception TYPE. The exception message is
    deliberately omitted: it can contain secrets (URLs with tokens,
    credentials) and the dead-letter table is not for that."""
    frames = "".join(traceback_module.format_tb(exc.__traceback__))
    return f"{frames}{type(exc).__name__}"


async def finish_and_schedule(
    engine: AsyncEngine,
    run_id: uuid.UUID,
    result: ExecutionResult,
    *,
    policy: RetryPolicy,
    schedule: Scheduler,
    task_id: str | None = None,
    traceback_text: str | None = None,
    extraction: PreparedExtraction | None = None,
    raw_document: CapturedDocument | None = None,
) -> FinishOutcome:
    hook = None if extraction is None else functools.partial(store_extraction, prepared=extraction)
    recorded_hook = (
        None
        if raw_document is None
        else functools.partial(
            mark_available,
            raw_document_id=raw_document.raw_document_id,
            retention_days=raw_document.retention_days,
        )
    )
    try:
        async with engine.begin() as conn:
            outcome = await finish_run(
                conn,
                run_id,
                result,
                policy=policy,
                task_id=task_id,
                traceback_text=traceback_text,
                after_success=hook,
                after_recorded=recorded_hook,
            )
    except SoftTimeLimitExceeded:
        raise
    except Exception as exc:
        if extraction is None and raw_document is None:
            raise
        # Rolled back: the run is still RUNNING and nothing was stored.
        # The caller records a failure for it in a fresh transaction.
        raise ExtractionStoreFailed(exc) from exc
    if outcome.kind is FinishKind.FAILED_INCONSISTENT:
        log.error("scrape_run_inconsistent_ownership", run_id=str(run_id))
    # Committed. Only now may a message reference the new row.
    if outcome.kind is FinishKind.RETRY_SCHEDULED and outcome.retry_run_id is not None:
        try:
            await asyncio.to_thread(
                schedule, outcome.retry_run_id, outcome.retry_delay_seconds or 0.0
            )
        except Exception:
            # The retry row is committed and QUEUED; the sweeper will
            # republish it once not_before + grace has passed.
            log.exception("scrape_retry_publish_failed", run_id=str(outcome.retry_run_id))
    return outcome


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


def _store_failure(cause: BaseException) -> tuple[ExecutionResult, str | None]:
    """The FAILED result for a run whose output could not be stored."""
    if isinstance(cause, DatasetChanged):
        # The dataset was edited or removed while we processed: a fresh
        # attempt re-reads it, so this one is worth retrying.
        return (
            failure_result(
                engine="HTTP",
                category=ErrorCategory.VALIDATION_ERROR,
                message="dataset changed while the document was being processed",
                retryable=True,
            ),
            None,
        )
    return (
        failure_result(
            engine="HTTP",
            category=ErrorCategory.INTERNAL_ERROR,
            message=f"could not store extracted records: {type(cause).__name__}",
            retryable=False,
        ),
        safe_traceback(cause),
    )


def _capture_failure(
    result: ExecutionResult, failure: CaptureFailure
) -> tuple[ExecutionResult, str | None, None]:
    """A successful fetch whose document could not be kept becomes a failed run
    (the scraper asked for the document). Fetch metadata is preserved; the
    extraction output is dropped with it."""
    failed = replace(
        result,
        success=False,
        body=None,
        error=ExecutionError(
            category=failure.category, message=failure.message, retryable=failure.retryable
        ),
    )
    trace = safe_traceback(failure.cause) if failure.cause is not None else None
    # Only unexpected faults carry a trace; an unavailable store or a missing
    # configuration is an expected, classified condition.
    if failure.category is not ErrorCategory.INTERNAL_ERROR:
        trace = None
    return failed, trace, None


def _disposition(outcome: FinishOutcome, result: ExecutionResult) -> RunDisposition:
    if outcome.kind is FinishKind.RETRY_SCHEDULED:
        return RunDisposition.RETRY_SCHEDULED
    return RunDisposition.SUCCEEDED if result.success else RunDisposition.FAILED


async def execute_run(
    run_id: uuid.UUID,
    *,
    resolver: AdapterResolver,
    policy: RetryPolicy | None = None,
    schedule: Scheduler | None = None,
    task_id: str | None = None,
    database_url: str | None = None,
) -> RunDisposition:
    active_policy = policy if policy is not None else build_retry_policy()
    active_schedule = schedule if schedule is not None else schedule_scrape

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
        trace: str | None = None
        extraction: PreparedExtraction | None = None
        context: ExecutionContext | None = None
        raw_body: bytes | None = None
        try:
            async with engine.connect() as conn:
                context = await build_execution_context(conn, run_id)
            engine_name = context.engine
            result = await resolver.resolve(context.engine).execute(context)
            # Held locally for raw capture (ADR-018): the extraction stage
            # drops the body from a failed result, and on_failure needs it.
            raw_body = result.body
            if result.success and wants_extraction(context):
                prepared_or_failure = await prepare_extraction(engine, context, result)
                if isinstance(prepared_or_failure, PreparedExtraction):
                    extraction = prepared_or_failure
                else:
                    result = prepared_or_failure
            result = replace(result, body=None)  # the body is not needed past this point
        except RunNotFound:  # pragma: no cover - claim just succeeded; FK guarantees the row
            log.error("scrape_run_vanished", run_id=str(run_id))
            return RunDisposition.NOT_FOUND
        except ContextBuildError as exc:
            category, message = _context_failure(exc)
            log.warning("scrape_context_failed", run_id=str(run_id), category=category.value)
            if category is ErrorCategory.INTERNAL_ERROR:
                trace = safe_traceback(exc)
            result = failure_result(
                engine=engine_name, category=category, message=message, retryable=False
            )
        except UnknownEngineError as exc:
            log.error("scrape_unknown_engine", run_id=str(run_id))
            trace = safe_traceback(exc)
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
            trace = safe_traceback(exc)
            result = failure_result(
                engine=engine_name,
                category=ErrorCategory.INTERNAL_ERROR,
                message=f"unexpected error: {type(exc).__name__}",
                retryable=False,
            )

        raw_document: CapturedDocument | None = None
        if context is not None:
            capture_policy = parse_storage_policy(context.configuration)
            if capture_policy.wants_capture(result.success):
                if raw_body is None:
                    # e.g. a body over the 5 MB capture cap, or a timeout (no document).
                    log.info("raw_capture_skipped", run_id=str(run_id), reason="no_body")
                else:
                    settings = get_worker_settings()
                    captured = await capture_raw_document(
                        engine,
                        build_object_store(),
                        context=context,
                        result=result,
                        body=raw_body,
                        retention_days=resolve_retention_days(
                            capture_policy,
                            default_days=settings.raw_default_retention_days,
                            max_days=settings.raw_max_retention_days,
                        ),
                    )
                    if isinstance(captured, CapturedDocument):
                        raw_document = captured
                    else:
                        log.error(
                            "raw_capture_failed",
                            run_id=str(run_id),
                            category=captured.category.value,
                            error_type=type(captured.cause).__name__ if captured.cause else None,
                        )
                        if result.success:
                            result, trace, extraction = _capture_failure(result, captured)
        raw_body = None

        try:
            finished = await finish_and_schedule(
                engine,
                run_id,
                result,
                policy=active_policy,
                schedule=active_schedule,
                task_id=task_id,
                traceback_text=trace,
                extraction=extraction,
                raw_document=raw_document,
            )
        except ExtractionStoreFailed as store_exc:
            log.error(
                "scrape_extraction_store_failed",
                run_id=str(run_id),
                error_type=type(store_exc.cause).__name__,
            )
            if extraction is not None:
                result, trace = _store_failure(store_exc.cause)
            # else: only the raw-document bookkeeping failed. The run keeps its
            # real outcome and the document stays PENDING for the reconciler.
            finished = await finish_and_schedule(
                engine,
                run_id,
                result,
                policy=active_policy,
                schedule=active_schedule,
                task_id=task_id,
                traceback_text=trace,
            )
        log.info(
            "scrape_run_finished",
            run_id=str(run_id),
            success=result.success,
            category=result.error.category.value if result.error else None,
            outcome=finished.kind.value,
        )
        return _disposition(finished, result)


async def _finish_soft_timeout(run_id: uuid.UUID, task_id: str | None) -> RunDisposition:
    result = failure_result(
        engine="HTTP",
        category=ErrorCategory.READ_TIMEOUT,
        message="task exceeded its time limit",
        retryable=True,
    )
    async with worker_engine() as engine:
        finished = await finish_and_schedule(
            engine,
            run_id,
            result,
            policy=build_retry_policy(),
            schedule=schedule_scrape,
            task_id=task_id,
        )
    return _disposition(finished, result)


@app.task(
    name=SCRAPE_TARGET_TASK_NAME,
    bind=True,
    acks_late=True,
    soft_time_limit=SCRAPE_SOFT_TIME_LIMIT_SECONDS,
    time_limit=SCRAPE_HARD_TIME_LIMIT_SECONDS,
)
def scrape_target(self, run_id: str) -> str:  # type: ignore[no-untyped-def]
    task_id = getattr(self.request, "id", None)
    try:
        parsed = uuid.UUID(run_id)
    except (ValueError, AttributeError, TypeError):
        log.error("scrape_invalid_run_id")
        return "INVALID"
    try:
        disposition = asyncio.run(
            execute_run(parsed, resolver=build_engine_resolver(), task_id=task_id)
        )
    except SoftTimeLimitExceeded:
        # UNVERIFIED: behaviour under a real prefork pool is not tested
        # (the test worker uses the solo pool). Best effort: fail the
        # still-RUNNING run (retryable) so it does not sit RUNNING.
        log.error("scrape_soft_time_limit", run_id=run_id)
        return asyncio.run(_finish_soft_timeout(parsed, task_id)).value
    return disposition.value
