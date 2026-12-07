"""Raw document capture (Phase 8, ADR-018).

After the fetch (and the pipeline, if any) the worker may keep the raw body
in object storage, per the scraper's `configuration.storage` policy:

    retain = off         never (the default)
    retain = on_failure  only when the run ends FAILED (a 5xx page, or a
                         document the pipeline could not process)
    retain = always      whenever a body was retained by the engine

Order inside one run (ADR-018 D2): PENDING row in its own transaction, then
the upload, then (in the finishing transaction, see
`worker.db.raw_documents.mark_available`) AVAILABLE. A crash anywhere leaves
a PENDING row, which the reconciler (stage 5) resolves; never an object
without a row.

A capture failure is returned, not raised, so the caller can decide: it
fails a run that would otherwise have SUCCEEDED (the scraper asked for the
document), and never masks a run that already failed.
"""

import hashlib
import uuid
from dataclasses import dataclass

import structlog
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.ext.asyncio import AsyncEngine

from packages.storage import ObjectStore, StorageError, StorageUnavailable, raw_document_key
from worker.core.errors import ErrorCategory
from worker.core.execution import ExecutionContext, ExecutionResult
from worker.db.raw_documents import insert_pending

log = structlog.get_logger("worker.processors.capture")


@dataclass(frozen=True)
class CapturedDocument:
    raw_document_id: uuid.UUID
    retention_days: int


@dataclass(frozen=True)
class CaptureFailure:
    category: ErrorCategory
    message: str  # fixed text, safe to store and show
    retryable: bool
    cause: BaseException | None = None


async def capture_raw_document(
    engine: AsyncEngine,
    store: ObjectStore | None,
    *,
    context: ExecutionContext,
    result: ExecutionResult,
    body: bytes,
    retention_days: int,
) -> CapturedDocument | CaptureFailure:
    if store is None:
        return CaptureFailure(
            ErrorCategory.VALIDATION_ERROR,
            "raw document storage is not configured",
            retryable=False,
        )
    key = raw_document_key(context.organization_id, context.execution_id)
    digest = hashlib.sha256(body).hexdigest()
    try:
        async with engine.begin() as conn:
            document_id = await insert_pending(
                conn,
                organization_id=context.organization_id,
                scrape_run_id=context.execution_id,
                provider=store.provider,
                bucket=store.bucket,
                object_key=key,
                content_hash=digest,
                content_length=len(body),
                content_type=result.content_type,
            )
        await store.put_object(key, body, content_type=result.content_type, sha256_hex=digest)
    except SoftTimeLimitExceeded:
        raise
    except StorageUnavailable as exc:
        return CaptureFailure(
            ErrorCategory.CONNECTION_FAILURE,
            "raw document storage was unavailable",
            retryable=True,
            cause=exc,
        )
    except Exception as exc:
        kind = "storage" if isinstance(exc, StorageError) else "metadata"
        return CaptureFailure(
            ErrorCategory.INTERNAL_ERROR,
            f"raw document capture failed ({kind}): {type(exc).__name__}",
            retryable=False,
            cause=exc,
        )
    log.info(
        "raw_document_captured",
        run_id=str(context.execution_id),
        raw_document_id=str(document_id),
        size_bytes=len(body),
    )
    return CapturedDocument(document_id, retention_days)
