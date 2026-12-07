"""Retention and reconciliation tasks (Phase 8 stage 5, ADR-018).

Triggered periodically by the scheduler (maintenance queue). All three are
idempotent and safe to run concurrently (row locks with SKIP LOCKED, the
per-dataset advisory lock), so duplicate triggers from several scheduler
instances cost nothing.

* `retention_sweep_raw`: AVAILABLE rows past `retention_until` and DELETING
  rows left by an earlier failure are deleted from storage, one row per
  transaction, then tombstoned.
* `retention_sweep_versions`: historical record versions that no dataset
  rule keeps are hard-deleted in batches; the latest version of a key never.
* `storage_reconcile`: PENDING rows older than the grace period are resolved
  only when provable (run recorded; object present and matching -> AVAILABLE,
  otherwise -> DELETED). With `scan=True` it also lists the bucket and
  REPORTS objects that no row accounts for; it never deletes unknown objects.

Storage failures never raise out of a task: they are counted and logged
(`retention_deletion_failed`), and the row stays resumable.
"""

import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine

from packages.storage import (
    ObjectStore,
    StorageError,
    StorageNotFound,
)
from worker.core.config import get_worker_settings
from worker.core.dispatch import (
    QUEUE_MAINTENANCE,
    RETENTION_RAW_TASK_NAME,
    RETENTION_VERSIONS_TASK_NAME,
    STORAGE_RECONCILE_TASK_NAME,
)
from worker.db import retention as db
from worker.db.engine import worker_engine
from worker.db.raw_documents import STATUS_AVAILABLE
from worker.db.tables import RUN_STATUS_QUEUED, RUN_STATUS_RUNNING
from worker.main import app
from worker.storage_runtime import build_object_store

log = structlog.get_logger("worker.tasks.retention")

SCAN_PAGE_SIZE = 1000
SCAN_PREFIX = "orgs/"
MAX_ORPHAN_EVENTS_PER_PASS = 100
DATASET_PAGE = 100


@dataclass(frozen=True)
class RawSweepResult:
    deleted: int = 0
    failed: int = 0
    stuck: int = 0
    storage_configured: bool = True


@dataclass(frozen=True)
class VersionSweepResult:
    datasets: int = 0
    deleted: int = 0
    failed_datasets: int = 0


@dataclass(frozen=True)
class ReconcileResult:
    promoted: int = 0
    tombstoned: int = 0
    skipped: int = 0
    failed: int = 0
    scanned: int = 0
    orphans: int = 0
    scan_truncated: bool = False
    storage_configured: bool = True


# --- raw documents ----------------------------------------------------------


async def sweep_raw(
    *,
    store: ObjectStore | None = None,
    batch_size: int | None = None,
    max_attempts: int | None = None,
    database_url: str | None = None,
    now: datetime | None = None,
) -> RawSweepResult:
    settings = get_worker_settings()
    active = store if store is not None else build_object_store()
    if active is None:
        log.warning("retention_storage_not_configured", task="retention_sweep_raw")
        return RawSweepResult(storage_configured=False)
    limit = batch_size if batch_size is not None else settings.raw_sweep_batch_size
    attempts = max_attempts if max_attempts is not None else settings.raw_delete_max_attempts

    deleted = failed = 0
    skip: set[uuid.UUID] = set()
    async with worker_engine(database_url) as engine:
        for _ in range(limit):
            try:
                outcome = await _delete_one(engine, active, attempts, skip, now)
            except Exception:
                log.exception("retention_pass_aborted", task="retention_sweep_raw")
                break
            if outcome is None:
                break
            if outcome:
                deleted += 1
            else:
                failed += 1

        async with engine.begin() as conn:
            stuck = await db.count_stuck_deleting(conn, max_attempts=attempts)
            if deleted:
                await db.insert_audit(
                    conn,
                    action="RAW_DOCUMENTS_EXPIRED",
                    organization_id=None,
                    resource_type="raw_document",
                    resource_id=None,
                    metadata={"deleted": deleted, "failed": failed},
                )
    if stuck:
        log.error("retention_deletion_failed", stuck=stuck, max_attempts=attempts)
    log.info("retention_pass_completed", task="retention_sweep_raw", deleted=deleted, failed=failed)
    return RawSweepResult(deleted, failed, stuck)


async def _delete_one(
    engine: AsyncEngine,
    store: ObjectStore,
    max_attempts: int,
    skip: set[uuid.UUID],
    now: datetime | None,
) -> bool | None:
    """True = deleted, False = storage failure, None = nothing left to do.
    A row that was claimed but not deleted is added to `skip` for this pass."""
    async with engine.begin() as conn:
        row = await db.claim_next_expired(conn, max_attempts=max_attempts, skip_ids=skip, now=now)
        if row is None:
            return None
        skip.add(row.id)
        if row.bucket != store.bucket:
            # Written to another bucket: never touch it through this one.
            log.error("retention_bucket_mismatch", raw_document_id=str(row.id))
            return False
        if row.status == STATUS_AVAILABLE:
            await db.set_deleting(conn, row.id)
        try:
            await store.delete_object(row.object_key)
        except StorageError as exc:
            await db.record_delete_failure(conn, row.id)
            log.warning(
                "object_delete_failed",
                raw_document_id=str(row.id),
                error_type=type(exc).__name__,
                attempt=row.deletion_attempts + 1,
            )
            return False
        await db.mark_deleted(conn, row.id)
        log.info(
            "retention_deletion_completed",
            raw_document_id=str(row.id),
            organization_id=str(row.organization_id),
            bytes=row.content_length,
        )
        return True


# --- record versions --------------------------------------------------------


async def sweep_versions(
    *,
    batch_size: int | None = None,
    max_batches: int | None = None,
    database_url: str | None = None,
    now: datetime | None = None,
) -> VersionSweepResult:
    settings = get_worker_settings()
    size = batch_size if batch_size is not None else settings.version_sweep_batch_size
    batches = max_batches if max_batches is not None else settings.version_sweep_max_batches

    datasets = deleted = failed = 0
    async with worker_engine(database_url) as engine:
        after: uuid.UUID | None = None
        while True:
            async with engine.connect() as conn:
                ids = await db.configured_dataset_ids(conn, after=after, limit=DATASET_PAGE)
            if not ids:
                break
            for dataset_id in ids:
                datasets += 1
                try:
                    deleted += await _sweep_dataset(engine, dataset_id, size, batches, now)
                except Exception:
                    # One dataset must not stop the others; it is retried next pass.
                    failed += 1
                    log.exception("retention_dataset_failed", dataset_id=str(dataset_id))
            after = ids[-1]
    log.info(
        "retention_pass_completed",
        task="retention_sweep_versions",
        datasets=datasets,
        deleted=deleted,
    )
    return VersionSweepResult(datasets, deleted, failed)


async def _sweep_dataset(
    engine: AsyncEngine,
    dataset_id: uuid.UUID,
    batch_size: int,
    max_batches: int,
    now: datetime | None,
) -> int:
    total = 0
    for _ in range(max_batches):
        async with engine.begin() as conn:
            policy = await db.lock_policy(conn, dataset_id)
            if policy is None:
                return total
            batch = await db.delete_expired_versions(conn, policy, batch_size=batch_size, now=now)
            if batch.deleted:
                await db.insert_audit(
                    conn,
                    action="DATASET_VERSIONS_PRUNED",
                    organization_id=policy.organization_id,
                    resource_type="dataset",
                    resource_id=str(dataset_id),
                    metadata={
                        "rows_deleted": batch.deleted,
                        "oldest_version_deleted": batch.min_version,
                        "newest_version_deleted": batch.max_version,
                        "keep_last": policy.keep_last,
                        "max_age_days": policy.max_age_days,
                    },
                )
        total += batch.deleted
        if batch.deleted < batch_size:
            break
    return total


# --- reconciliation ---------------------------------------------------------


async def reconcile(
    *,
    store: ObjectStore | None = None,
    scan: bool = False,
    database_url: str | None = None,
    now: datetime | None = None,
) -> ReconcileResult:
    settings = get_worker_settings()
    active = store if store is not None else build_object_store()
    if active is None:
        log.warning("retention_storage_not_configured", task="storage_reconcile")
        return ReconcileResult(storage_configured=False)

    promoted = tombstoned = skipped = failed = 0
    scanned = orphans = 0
    truncated = False
    async with worker_engine(database_url) as engine:
        async with engine.connect() as conn:
            pending = await db.list_stale_pending(
                conn,
                older_than_seconds=settings.raw_pending_grace_seconds,
                limit=settings.raw_sweep_batch_size,
                now=now,
            )
        for doc_id in pending:
            try:
                outcome = await _reconcile_pending(engine, active, doc_id)
            except Exception:
                failed += 1
                log.exception("reconcile_pending_failed", raw_document_id=str(doc_id))
                continue
            if outcome == "promoted":
                promoted += 1
            elif outcome == "tombstoned":
                tombstoned += 1
            elif outcome == "failed":
                failed += 1
            else:
                skipped += 1

        if scan:
            scanned, orphans, truncated = await _scan_for_orphans(
                engine, active, settings.reconcile_scan_max_keys
            )
    log.info(
        "storage_reconcile_completed",
        promoted=promoted,
        tombstoned=tombstoned,
        skipped=skipped,
        failed=failed,
        scanned=scanned,
        orphans=orphans,
        scan_truncated=truncated,
    )
    return ReconcileResult(promoted, tombstoned, skipped, failed, scanned, orphans, truncated)


async def _reconcile_pending(engine: AsyncEngine, store: ObjectStore, doc_id: uuid.UUID) -> str:
    settings = get_worker_settings()
    async with engine.begin() as conn:
        row = await db.lock_pending(conn, doc_id)
        if row is None:
            return "skipped"  # finished meanwhile, or another worker holds it
        if row.run_status in (RUN_STATUS_QUEUED, RUN_STATUS_RUNNING):
            return "skipped"  # not provably abandoned
        if row.bucket != store.bucket:
            log.error("retention_bucket_mismatch", raw_document_id=str(row.id))
            return "skipped"
        try:
            info = await store.head_object(row.object_key)
        except StorageNotFound:
            await db.mark_deleted(conn, row.id)  # nothing was ever stored
            log.info("reconcile_pending_tombstoned", raw_document_id=str(row.id), object="absent")
            return "tombstoned"
        except StorageError as exc:
            log.warning(
                "reconcile_head_failed", raw_document_id=str(row.id), error_type=type(exc).__name__
            )
            return "failed"
        matches = info.content_length == row.content_length and (
            info.sha256_hex is None or info.sha256_hex == row.content_hash
        )
        if matches:
            retention_days = settings.raw_default_retention_days
            await db.promote_pending(conn, row.id, retention_days=retention_days)
            log.info("reconcile_pending_promoted", raw_document_id=str(row.id))
            return "promoted"
        await db.set_deleting(conn, row.id)
        try:
            await store.delete_object(row.object_key)
        except StorageError as exc:
            await db.record_delete_failure(conn, row.id)
            log.warning(
                "object_delete_failed", raw_document_id=str(row.id), error_type=type(exc).__name__
            )
            return "failed"
        await db.mark_deleted(conn, row.id)
        log.info("reconcile_pending_tombstoned", raw_document_id=str(row.id), object="mismatch")
        return "tombstoned"


async def _scan_for_orphans(
    engine: AsyncEngine, store: ObjectStore, max_keys: int
) -> tuple[int, int, bool]:
    """Lists the bucket under `orgs/` and reports objects no live row accounts
    for. Report only: nothing is deleted. Returns (scanned, orphans, truncated)."""
    scanned = orphans = 0
    token: str | None = None
    while scanned < max_keys:
        page = await store.list_objects(SCAN_PREFIX, limit=SCAN_PAGE_SIZE, continuation_token=token)
        keys = [o.key for o in page.objects]
        async with engine.connect() as conn:
            known = await db.known_object_keys(conn, bucket=store.bucket, keys=keys)
        for key in keys:
            status = known.get(key)
            if status is None or status == "DELETED":
                orphans += 1
                if orphans <= MAX_ORPHAN_EVENTS_PER_PASS:
                    log.warning(
                        "orphan_object_detected",
                        object_key=key,
                        reason="no_row" if status is None else "row_deleted",
                    )
        scanned += len(keys)
        token = page.next_token
        if token is None:
            return scanned, orphans, False
    return scanned, orphans, True


# --- celery entry points ----------------------------------------------------


@app.task(name=RETENTION_RAW_TASK_NAME, queue=QUEUE_MAINTENANCE)
def retention_sweep_raw() -> dict[str, int | bool]:
    r = asyncio.run(sweep_raw())
    return {
        "deleted": r.deleted,
        "failed": r.failed,
        "stuck": r.stuck,
        "storage_configured": r.storage_configured,
    }


@app.task(name=RETENTION_VERSIONS_TASK_NAME, queue=QUEUE_MAINTENANCE)
def retention_sweep_versions() -> dict[str, int]:
    r = asyncio.run(sweep_versions())
    return {"datasets": r.datasets, "deleted": r.deleted, "failed_datasets": r.failed_datasets}


@app.task(name=STORAGE_RECONCILE_TASK_NAME, queue=QUEUE_MAINTENANCE)
def storage_reconcile(scan: bool = False) -> dict[str, int | bool]:
    r = asyncio.run(reconcile(scan=scan))
    return {
        "promoted": r.promoted,
        "tombstoned": r.tombstoned,
        "skipped": r.skipped,
        "failed": r.failed,
        "scanned": r.scanned,
        "orphans": r.orphans,
        "scan_truncated": r.scan_truncated,
        "storage_configured": r.storage_configured,
    }


__all__ = [
    "RawSweepResult",
    "ReconcileResult",
    "VersionSweepResult",
    "reconcile",
    "retention_sweep_raw",
    "retention_sweep_versions",
    "storage_reconcile",
    "sweep_raw",
    "sweep_versions",
]
