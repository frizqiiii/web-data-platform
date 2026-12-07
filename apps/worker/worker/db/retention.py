"""Retention and reconciliation queries (Phase 8 stage 5, ADR-018).

Every function takes the caller's connection, so the caller decides the
transaction. The rules that matter:

* A raw document row is never removed: it moves AVAILABLE -> DELETING ->
  DELETED (tombstone). The object is deleted while the row is locked
  (`FOR UPDATE SKIP LOCKED`), so two workers never delete the same row.
* Record versions: the highest version of every key is never deleted. A
  historical version is deleted only if it is kept by none of the dataset's
  rules (`version_keep_last`, `version_max_age_days`). The sweep holds the
  same per-dataset advisory lock as the extraction writer.
* This module is the only worker code that deletes from `extracted_records`.
"""

import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from worker.db.extraction import advisory_key
from worker.db.raw_documents import (
    STATUS_AVAILABLE,
    STATUS_DELETED,
    STATUS_DELETING,
    STATUS_PENDING,
)
from worker.db.tables import audit_logs, datasets, extracted_records, raw_documents, scrape_runs

# --- raw documents ----------------------------------------------------------


@dataclass(frozen=True)
class RawDocRow:
    id: uuid.UUID
    organization_id: uuid.UUID
    scrape_run_id: uuid.UUID
    bucket: str
    object_key: str
    status: str
    content_hash: str
    content_length: int
    deletion_attempts: int
    run_status: str | None = None


_RAW_COLUMNS = (
    raw_documents.c.id,
    raw_documents.c.organization_id,
    raw_documents.c.scrape_run_id,
    raw_documents.c.bucket,
    raw_documents.c.object_key,
    raw_documents.c.status,
    raw_documents.c.content_hash,
    raw_documents.c.content_length,
    raw_documents.c.deletion_attempts,
)


def _to_row(row: Any, run_status: str | None = None) -> RawDocRow:
    return RawDocRow(
        id=row.id,
        organization_id=row.organization_id,
        scrape_run_id=row.scrape_run_id,
        bucket=row.bucket,
        object_key=row.object_key,
        status=row.status,
        content_hash=row.content_hash,
        content_length=row.content_length,
        deletion_attempts=row.deletion_attempts,
        run_status=run_status,
    )


async def claim_next_expired(
    conn: AsyncConnection,
    *,
    max_attempts: int,
    skip_ids: Collection[uuid.UUID] = (),
    now: datetime | None = None,
) -> RawDocRow | None:
    """Locks one row that is due: AVAILABLE past `retention_until`, or a
    DELETING row to resume (fewer than `max_attempts` failures). Rows locked by
    another worker are skipped."""
    moment = now or datetime.now(UTC)
    due = or_(
        and_(
            raw_documents.c.status == STATUS_AVAILABLE,
            raw_documents.c.retention_until.is_not(None),
            raw_documents.c.retention_until < moment,
        ),
        and_(
            raw_documents.c.status == STATUS_DELETING,
            raw_documents.c.deletion_attempts < max_attempts,
        ),
    )
    stmt = select(*_RAW_COLUMNS).where(due)
    if skip_ids:
        stmt = stmt.where(raw_documents.c.id.not_in(list(skip_ids)))
    stmt = stmt.order_by(raw_documents.c.created_at).limit(1).with_for_update(skip_locked=True)
    row = (await conn.execute(stmt)).first()
    return None if row is None else _to_row(row)


async def set_deleting(conn: AsyncConnection, doc_id: uuid.UUID) -> None:
    """AVAILABLE/PENDING -> DELETING (already DELETING stays as it is)."""
    await conn.execute(
        update(raw_documents)
        .where(
            raw_documents.c.id == doc_id,
            raw_documents.c.status.in_([STATUS_AVAILABLE, STATUS_PENDING]),
        )
        .values(status=STATUS_DELETING)
    )


async def mark_deleted(conn: AsyncConnection, doc_id: uuid.UUID) -> bool:
    """DELETING/PENDING -> DELETED tombstone. False when it was not in such a state."""
    result = await conn.execute(
        update(raw_documents)
        .where(
            raw_documents.c.id == doc_id,
            raw_documents.c.status.in_([STATUS_DELETING, STATUS_PENDING]),
        )
        .values(status=STATUS_DELETED, deleted_at=func.now())
    )
    return bool(result.rowcount == 1)


async def record_delete_failure(conn: AsyncConnection, doc_id: uuid.UUID) -> None:
    await conn.execute(
        update(raw_documents)
        .where(raw_documents.c.id == doc_id)
        .values(deletion_attempts=raw_documents.c.deletion_attempts + 1)
    )


async def count_stuck_deleting(conn: AsyncConnection, *, max_attempts: int) -> int:
    count = await conn.scalar(
        select(func.count())
        .select_from(raw_documents)
        .where(
            raw_documents.c.status == STATUS_DELETING,
            raw_documents.c.deletion_attempts >= max_attempts,
        )
    )
    return int(count or 0)


async def list_stale_pending(
    conn: AsyncConnection, *, older_than_seconds: int, limit: int, now: datetime | None = None
) -> list[uuid.UUID]:
    cutoff = (now or datetime.now(UTC)) - timedelta(seconds=older_than_seconds)
    rows = await conn.execute(
        select(raw_documents.c.id)
        .where(raw_documents.c.status == STATUS_PENDING, raw_documents.c.created_at < cutoff)
        .order_by(raw_documents.c.created_at)
        .limit(limit)
    )
    return [r.id for r in rows]


async def lock_pending(conn: AsyncConnection, doc_id: uuid.UUID) -> RawDocRow | None:
    """Locks a PENDING row together with the status of its run."""
    row = (
        await conn.execute(
            select(*_RAW_COLUMNS, scrape_runs.c.status.label("run_status"))
            .select_from(
                raw_documents.join(scrape_runs, scrape_runs.c.id == raw_documents.c.scrape_run_id)
            )
            .where(raw_documents.c.id == doc_id, raw_documents.c.status == STATUS_PENDING)
            .with_for_update(of=raw_documents, skip_locked=True)
        )
    ).first()
    return None if row is None else _to_row(row, row.run_status)


async def promote_pending(conn: AsyncConnection, doc_id: uuid.UUID, *, retention_days: int) -> bool:
    now = datetime.now(UTC)
    result = await conn.execute(
        update(raw_documents)
        .where(raw_documents.c.id == doc_id, raw_documents.c.status == STATUS_PENDING)
        .values(
            status=STATUS_AVAILABLE,
            stored_at=now,
            retention_until=now + timedelta(days=retention_days),
        )
    )
    return bool(result.rowcount == 1)


async def known_object_keys(
    conn: AsyncConnection, *, bucket: str, keys: Sequence[str]
) -> dict[str, str]:
    """object_key -> status for the keys that have a row in this bucket."""
    if not keys:
        return {}
    rows = await conn.execute(
        select(raw_documents.c.object_key, raw_documents.c.status).where(
            raw_documents.c.bucket == bucket, raw_documents.c.object_key.in_(list(keys))
        )
    )
    return {r.object_key: r.status for r in rows}


# --- record versions --------------------------------------------------------


@dataclass(frozen=True)
class VersionPolicy:
    dataset_id: uuid.UUID
    organization_id: uuid.UUID
    keep_last: int | None
    max_age_days: int | None


@dataclass(frozen=True)
class VersionBatch:
    deleted: int
    min_version: int | None
    max_version: int | None


async def configured_dataset_ids(
    conn: AsyncConnection, *, after: uuid.UUID | None, limit: int
) -> list[uuid.UUID]:
    """Datasets with at least one retention rule, in id order (keyset paging)."""
    stmt = select(datasets.c.id).where(
        or_(datasets.c.version_keep_last.is_not(None), datasets.c.version_max_age_days.is_not(None))
    )
    if after is not None:
        stmt = stmt.where(datasets.c.id > after)
    rows = await conn.execute(stmt.order_by(datasets.c.id).limit(limit))
    return [r.id for r in rows]


async def lock_policy(conn: AsyncConnection, dataset_id: uuid.UUID) -> VersionPolicy | None:
    """Takes the dataset's advisory lock (the extraction writer's lock), then
    reads the policy, so a policy change and a concurrent extraction are both
    seen consistently. None = dataset gone or no rule configured any more."""
    await conn.execute(select(func.pg_advisory_xact_lock(advisory_key(dataset_id))))
    row = (
        await conn.execute(
            select(
                datasets.c.id,
                datasets.c.organization_id,
                datasets.c.version_keep_last,
                datasets.c.version_max_age_days,
            ).where(datasets.c.id == dataset_id)
        )
    ).first()
    if row is None or (row.version_keep_last is None and row.version_max_age_days is None):
        return None
    return VersionPolicy(
        row.id, row.organization_id, row.version_keep_last, row.version_max_age_days
    )


async def delete_expired_versions(
    conn: AsyncConnection, policy: VersionPolicy, *, batch_size: int, now: datetime | None = None
) -> VersionBatch:
    """Deletes up to `batch_size` historical versions that no rule keeps."""
    moment = now or datetime.now(UTC)
    rank = (
        func.row_number()
        .over(
            partition_by=extracted_records.c.record_key,
            order_by=extracted_records.c.version.desc(),
        )
        .label("rn")
    )
    ranked = (
        select(
            extracted_records.c.id,
            extracted_records.c.version,
            extracted_records.c.extracted_at,
            rank,
        )
        .where(
            extracted_records.c.dataset_id == policy.dataset_id,
            extracted_records.c.organization_id == policy.organization_id,
        )
        .subquery()
    )
    conditions = [ranked.c.rn > 1]  # the latest version of a key is never deleted
    if policy.keep_last is not None:
        conditions.append(ranked.c.rn > policy.keep_last)
    if policy.max_age_days is not None:
        conditions.append(ranked.c.extracted_at < moment - timedelta(days=policy.max_age_days))
    candidates = (
        await conn.execute(
            select(ranked.c.id, ranked.c.version)
            .where(and_(*conditions))
            .order_by(ranked.c.extracted_at, ranked.c.id)
            .limit(batch_size)
        )
    ).all()
    if not candidates:
        return VersionBatch(0, None, None)
    ids = [c.id for c in candidates]
    result = await conn.execute(
        delete(extracted_records).where(
            extracted_records.c.id.in_(ids),
            extracted_records.c.dataset_id == policy.dataset_id,
        )
    )
    versions = [c.version for c in candidates]
    return VersionBatch(int(result.rowcount), min(versions), max(versions))


# --- audit ------------------------------------------------------------------


async def insert_audit(
    conn: AsyncConnection,
    *,
    action: str,
    organization_id: uuid.UUID | None,
    resource_type: str | None,
    resource_id: str | None,
    metadata: dict[str, Any],
) -> None:
    """Aggregate audit row written by a system task: counts and ids only."""
    await conn.execute(
        audit_logs.insert().values(
            id=uuid.uuid4(),
            organization_id=organization_id,
            user_id=None,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            metadata=metadata,
            created_at=func.now(),
            updated_at=func.now(),
        )
    )
