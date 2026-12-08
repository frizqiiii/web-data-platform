"""Replay of a retained raw document (Phase 8 stage 6, ADR-018 D9, decision 13A).

Re-runs the Phase 7 pipeline over the stored bytes WITHOUT fetching again and
without a new run type: `prepare_extraction` + `store_extraction`, with the
scraper's CURRENT extraction rules. Typical use: a document was kept
(`on_failure`) because extraction failed; the rules were fixed; replay it.

Rules (each is a distinct outcome, nothing is written unless STORED):

* only an AVAILABLE document, read through the configured bucket;
* only a run that has NO extraction summary yet (`run_extractions` has one
  row per run, so a run is replayed at most once);
* the document's organization must match the run's (tenant guard);
* the scraper must be ACTIVE and still have extraction rules. Its version may
  have changed since the job was created (that is the point of replaying), so
  the records carry the CURRENT scraper version;
* the stored bytes are size- and SHA-256-verified before use.

The run's own status is NOT rewritten: a run that failed with PARSER_FAILURE
stays FAILED, now with an extraction summary and records linked to it. The
replay is audited (`RAW_DOCUMENT_REPLAYED`, ids and counts only), atomically
with the records. There is no API trigger yet; run it by hand:

    celery -A worker.main call worker.tasks.replay.replay_raw_document \\
        --args='["<raw document id>"]'
"""

import asyncio
import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import structlog
from sqlalchemy.exc import IntegrityError

from packages.storage import (
    ObjectStore,
    StorageError,
    StorageIntegrityError,
    StorageNotFound,
    StorageObjectTooLarge,
)
from worker.core.dispatch import QUEUE_MAINTENANCE, REPLAY_TASK_NAME
from worker.core.execution import ExecutionResult
from worker.db.context_builder import ContextBuildError, assemble_context, fetch_context_row
from worker.db.engine import worker_engine
from worker.db.extraction import DatasetChanged, PreparedExtraction, store_extraction
from worker.db.raw_documents import STATUS_AVAILABLE
from worker.db.replay import has_extraction, load_document
from worker.db.retention import insert_audit
from worker.db.writes import RunKey
from worker.main import app
from worker.processors.extraction import prepare_extraction, wants_extraction
from worker.storage_runtime import build_object_store

log = structlog.get_logger("worker.tasks.replay")


class ReplayOutcome(StrEnum):
    STORED = "STORED"
    NOT_FOUND = "NOT_FOUND"
    NOT_AVAILABLE = "NOT_AVAILABLE"
    ALREADY_EXTRACTED = "ALREADY_EXTRACTED"
    NOT_CONFIGURED = "NOT_CONFIGURED"
    CONTEXT_FAILED = "CONTEXT_FAILED"
    STORAGE_NOT_CONFIGURED = "STORAGE_NOT_CONFIGURED"
    STORAGE_UNAVAILABLE = "STORAGE_UNAVAILABLE"
    OBJECT_MISSING = "OBJECT_MISSING"
    INTEGRITY_FAILED = "INTEGRITY_FAILED"
    PROCESSING_FAILED = "PROCESSING_FAILED"
    DATASET_CHANGED = "DATASET_CHANGED"


@dataclass(frozen=True)
class ReplayResult:
    outcome: ReplayOutcome
    detail: str | None = None  # a fixed token (error category / exception class), never content
    created: int = 0
    updated: int = 0
    unchanged: int = 0


def _done(outcome: ReplayOutcome, doc_id: uuid.UUID, detail: str | None = None) -> ReplayResult:
    log.info("raw_document_replay_finished", raw_document_id=str(doc_id), outcome=outcome.value)
    return ReplayResult(outcome, detail)


async def replay(
    raw_document_id: uuid.UUID,
    *,
    store: ObjectStore | None = None,
    database_url: str | None = None,
) -> ReplayResult:
    active = store if store is not None else build_object_store()
    if active is None:
        return _done(ReplayOutcome.STORAGE_NOT_CONFIGURED, raw_document_id)

    async with worker_engine(database_url) as engine:
        async with engine.connect() as conn:
            doc = await load_document(conn, raw_document_id)
            if doc is None:
                return _done(ReplayOutcome.NOT_FOUND, raw_document_id)
            if doc.status != STATUS_AVAILABLE or doc.bucket != active.bucket:
                return _done(ReplayOutcome.NOT_AVAILABLE, raw_document_id)
            if await has_extraction(conn, doc.scrape_run_id):
                return _done(ReplayOutcome.ALREADY_EXTRACTED, raw_document_id)
            row = await fetch_context_row(conn, doc.scrape_run_id)

        if row is None or row["run_organization_id"] != doc.organization_id:
            return _done(ReplayOutcome.CONTEXT_FAILED, raw_document_id, "tenant_mismatch")
        # The scraper's version normally changed (its rules were edited): replay
        # uses the CURRENT configuration, so the version check is relaxed.
        row = {**row, "job_scraper_version": row["scraper_version"]}
        try:
            context = assemble_context(row)
        except ContextBuildError as exc:
            return _done(ReplayOutcome.CONTEXT_FAILED, raw_document_id, type(exc).__name__)
        if not wants_extraction(context):
            return _done(ReplayOutcome.NOT_CONFIGURED, raw_document_id)

        try:
            stored = await active.get_object(
                doc.object_key,
                max_bytes=doc.content_length,
                expected_sha256_hex=doc.content_hash,
            )
        except StorageNotFound:
            return _done(ReplayOutcome.OBJECT_MISSING, raw_document_id)
        except (StorageIntegrityError, StorageObjectTooLarge):
            log.error("object_integrity_check_failed", raw_document_id=str(raw_document_id))
            return _done(ReplayOutcome.INTEGRITY_FAILED, raw_document_id)
        except StorageError as exc:
            return _done(ReplayOutcome.STORAGE_UNAVAILABLE, raw_document_id, type(exc).__name__)

        result = ExecutionResult(
            success=True,
            engine=context.engine,
            final_url=doc.final_url,
            http_status=None,
            content_type=doc.content_type,
            response_size_bytes=len(stored.body),
            duration_ms=0,
            safe_response_headers={},
            error=None,
            body=stored.body,
        )
        prepared = await prepare_extraction(engine, context, result)
        if not isinstance(prepared, PreparedExtraction):
            category = prepared.error.category.value if prepared.error else "UNKNOWN"
            return _done(ReplayOutcome.PROCESSING_FAILED, raw_document_id, category)

        key = RunKey(doc.scrape_run_id, row["run_job_id"], doc.organization_id)
        try:
            async with engine.begin() as conn:
                if await has_extraction(conn, doc.scrape_run_id):
                    return _done(ReplayOutcome.ALREADY_EXTRACTED, raw_document_id)
                summary = await store_extraction(conn, key, prepared=prepared)
                await insert_audit(
                    conn,
                    action="RAW_DOCUMENT_REPLAYED",
                    organization_id=doc.organization_id,
                    resource_type="raw_document",
                    resource_id=str(doc.id),
                    metadata={
                        "scrape_run_id": str(doc.scrape_run_id),
                        "records_created": summary.created,
                        "records_updated": summary.updated,
                        "records_unchanged": summary.unchanged,
                    },
                )
        except DatasetChanged:
            return _done(ReplayOutcome.DATASET_CHANGED, raw_document_id)
        except IntegrityError:
            # A concurrent replay won the run_extractions primary key.
            return _done(ReplayOutcome.ALREADY_EXTRACTED, raw_document_id)

    log.info(
        "raw_document_replayed",
        raw_document_id=str(raw_document_id),
        created=summary.created,
        updated=summary.updated,
        unchanged=summary.unchanged,
    )
    return ReplayResult(
        ReplayOutcome.STORED,
        None,
        created=summary.created,
        updated=summary.updated,
        unchanged=summary.unchanged,
    )


@app.task(name=REPLAY_TASK_NAME, queue=QUEUE_MAINTENANCE)
def replay_raw_document(raw_document_id: str) -> dict[str, Any]:
    r = asyncio.run(replay(uuid.UUID(raw_document_id)))
    return {
        "outcome": r.outcome.value,
        "detail": r.detail,
        "created": r.created,
        "updated": r.updated,
        "unchanged": r.unchanged,
    }


__all__ = ["ReplayOutcome", "ReplayResult", "replay", "replay_raw_document"]
