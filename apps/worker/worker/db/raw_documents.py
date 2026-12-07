"""Worker persistence for raw document metadata (Phase 8, ADR-018).

Two steps, in different transactions on purpose:

* `insert_pending` runs BEFORE the upload (own short transaction), so an
  object that exists in storage always has a row pointing at it.
* `mark_available` runs INSIDE the transaction that records the run's
  outcome (`finish_run(after_recorded=...)`), so a document is AVAILABLE
  if and only if its run was recorded.

The worker never deletes rows (retention only moves them towards DELETED,
stage 5) and never reads bytes through this module.
"""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from worker.db.tables import raw_documents
from worker.db.writes import RunKey

STATUS_PENDING = "PENDING"
STATUS_AVAILABLE = "AVAILABLE"
STATUS_DELETING = "DELETING"
STATUS_DELETED = "DELETED"
MAX_CONTENT_TYPE_LENGTH = 255


class RawDocumentStateChanged(Exception):
    """The PENDING row was not found in the expected state when finishing."""


async def insert_pending(
    conn: AsyncConnection,
    *,
    organization_id: uuid.UUID,
    scrape_run_id: uuid.UUID,
    provider: str,
    bucket: str,
    object_key: str,
    content_hash: str,
    content_length: int,
    content_type: str | None,
) -> uuid.UUID:
    """Idempotent per run: a second call returns the existing row's id."""
    stmt = (
        pg_insert(raw_documents)
        .values(
            id=uuid.uuid4(),
            organization_id=organization_id,
            scrape_run_id=scrape_run_id,
            storage_provider=provider,
            bucket=bucket,
            object_key=object_key,
            content_hash=content_hash,
            content_length=content_length,
            content_type=content_type[:MAX_CONTENT_TYPE_LENGTH] if content_type else None,
            status=STATUS_PENDING,
            created_at=func.now(),
            deletion_attempts=0,
        )
        .on_conflict_do_nothing(index_elements=[raw_documents.c.scrape_run_id])
        .returning(raw_documents.c.id)
    )
    inserted = (await conn.execute(stmt)).first()
    if inserted is not None:
        new_id: uuid.UUID = inserted.id
        return new_id
    existing = await conn.scalar(
        select(raw_documents.c.id).where(
            raw_documents.c.scrape_run_id == scrape_run_id,
            raw_documents.c.organization_id == organization_id,
        )
    )
    if existing is None:  # pragma: no cover - the conflict proves a row exists
        raise RawDocumentStateChanged("raw document row vanished")
    existing_id: uuid.UUID = existing
    return existing_id


async def mark_available(
    conn: AsyncConnection,
    key: RunKey,
    *,
    raw_document_id: uuid.UUID,
    retention_days: int,
) -> None:
    now = datetime.now(UTC)
    result = await conn.execute(
        update(raw_documents)
        .where(
            raw_documents.c.id == raw_document_id,
            raw_documents.c.organization_id == key.organization_id,
            raw_documents.c.scrape_run_id == key.run_id,
            raw_documents.c.status == STATUS_PENDING,
        )
        .values(
            status=STATUS_AVAILABLE,
            stored_at=now,
            retention_until=now + timedelta(days=retention_days),
        )
    )
    if result.rowcount != 1:
        raise RawDocumentStateChanged("raw document was not PENDING when the run finished")
