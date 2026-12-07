"""Raw document download and deletion (Phase 8, ADR-018).

State changes follow the model's state machine. The database is committed
BETWEEN the state change and the object-store call, so no transaction is
held open across network I/O, and an interrupted delete is left in
DELETING where the retention sweeper (stage 5) finishes it.
"""

import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.raw_document import RawDocument, RawDocumentStatus
from packages.storage import (
    ObjectStore,
    StorageError,
    StorageIntegrityError,
    StorageNotFound,
    StorageObjectTooLarge,
)

logger = logging.getLogger(__name__)


class StorageNotConfigured(Exception):
    pass


class DocumentNotReady(Exception):
    """PENDING: the worker has not finished storing it."""


class DocumentGone(Exception):
    """DELETING / DELETED / MISSING: there are no bytes to serve."""


class IntegrityFailure(Exception):
    pass


class StorageFailure(Exception):
    """Any other storage problem; the cause is logged, never returned."""


def _check_store(doc: RawDocument, store: ObjectStore | None) -> ObjectStore:
    if store is None:
        raise StorageNotConfigured
    # A row written to another bucket must never be read through this one.
    if doc.bucket != store.bucket:
        logger.error("raw document %s belongs to another bucket than the configured one", doc.id)
        raise StorageFailure
    return store


async def get_for_run(
    db: AsyncSession, *, organization_id: uuid.UUID, run_id: uuid.UUID
) -> RawDocument | None:
    doc: RawDocument | None = await db.scalar(
        select(RawDocument).where(
            RawDocument.scrape_run_id == run_id,
            RawDocument.organization_id == organization_id,
        )
    )
    return doc


async def read_bytes(db: AsyncSession, doc: RawDocument, store: ObjectStore | None) -> bytes:
    """Verified bytes of an AVAILABLE document. Commits when it changes state."""
    if doc.status == RawDocumentStatus.PENDING.value:
        raise DocumentNotReady
    if doc.status != RawDocumentStatus.AVAILABLE.value:
        raise DocumentGone
    active = _check_store(doc, store)
    try:
        stored = await active.get_object(
            doc.object_key,
            max_bytes=doc.content_length,
            expected_sha256_hex=doc.content_hash,
        )
    except StorageNotFound:
        doc.status = RawDocumentStatus.MISSING.value
        await db.flush()
        raise DocumentGone from None
    except (StorageIntegrityError, StorageObjectTooLarge):
        logger.error("raw document %s failed integrity verification", doc.id)
        raise IntegrityFailure from None
    except StorageError as exc:
        logger.warning("raw document %s read failed: %s", doc.id, type(exc).__name__)
        raise StorageFailure from None
    return stored.body


async def lock(db: AsyncSession, doc_id: uuid.UUID) -> RawDocument:
    doc = await db.scalar(
        select(RawDocument)
        .where(RawDocument.id == doc_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if doc is None:  # cannot happen: rows are never hard-deleted
        raise DocumentGone
    return doc


async def begin_delete(db: AsyncSession, doc_id: uuid.UUID, store: ObjectStore | None) -> bool:
    """Moves the row to DELETING and commits. False = already DELETED (nothing to do)."""
    doc = await lock(db, doc_id)
    if doc.status == RawDocumentStatus.DELETED.value:
        await db.rollback()
        return False
    if doc.status == RawDocumentStatus.PENDING.value:
        await db.rollback()
        raise DocumentNotReady
    try:
        _check_store(doc, store)
    except Exception:
        await db.rollback()
        raise
    doc.status = RawDocumentStatus.DELETING.value
    await db.commit()
    return True


async def finish_delete(db: AsyncSession, doc_id: uuid.UUID, store: ObjectStore) -> bool:
    """Deletes the object, then writes the tombstone. True when this call wrote it."""
    doc = await db.scalar(select(RawDocument).where(RawDocument.id == doc_id))
    if doc is None:
        raise DocumentGone
    key = doc.object_key
    try:
        await store.delete_object(key)
    except StorageError as exc:
        logger.warning("raw document %s delete failed: %s", doc_id, type(exc).__name__)
        locked = await lock(db, doc_id)
        locked.deletion_attempts = locked.deletion_attempts + 1
        await db.commit()
        raise StorageFailure from None
    doc = await lock(db, doc_id)
    if doc.status == RawDocumentStatus.DELETED.value:
        await db.rollback()
        return False
    doc.status = RawDocumentStatus.DELETED.value
    doc.deleted_at = datetime.now(UTC)
    await db.flush()
    return True
