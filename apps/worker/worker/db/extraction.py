"""Worker persistence for extracted data (Phase 7 stage 4, ADR-016).

`store_extraction` runs INSIDE the transaction that records the run as
SUCCEEDED (see `finish_run(after_success=...)`), so records, validation
failures, the per-run summary and the run's status commit or roll back
together.

Concurrency: two runs writing the same dataset (two targets, two jobs, a
schedule firing during a manual run) must not both decide "version 1" for the
same record key. Writers are serialized per dataset with a transaction-level
advisory lock taken BEFORE the latest versions are read; the unique
constraint (dataset_id, record_key, version) remains the backstop. The
dataset row is also locked FOR SHARE so its schema cannot change between the
validation the pipeline did and the insert.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection

from packages.pipeline.process import UNCHANGED, ProcessedBatch, plan_versions
from worker.db.tables import (
    datasets,
    extracted_records,
    record_validation_failures,
    run_extractions,
)
from worker.db.writes import RunKey

# Rows per INSERT statement (asyncpg allows 32767 bind parameters per query).
_INSERT_CHUNK = 500


@dataclass(frozen=True)
class DatasetRow:
    id: uuid.UUID
    schema_definition: dict
    schema_version: int


@dataclass(frozen=True)
class PreparedExtraction:
    """Everything `store_extraction` needs, computed OUTSIDE the transaction."""

    dataset_id: uuid.UUID
    schema_version: int
    batch: ProcessedBatch
    scraper_id: uuid.UUID
    target_id: uuid.UUID | None
    scraper_version: int
    source_url: str | None


@dataclass(frozen=True)
class StoredExtraction:
    created: int
    updated: int
    unchanged: int


class DatasetChanged(Exception):
    """The dataset was deleted or its schema changed after the pipeline ran."""


class ExtractionStoreFailed(Exception):
    """Storing failed and the transaction rolled back; `cause` says why."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(type(cause).__name__)
        self.cause = cause


async def load_dataset(
    conn: AsyncConnection,
    *,
    dataset_id: uuid.UUID,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
) -> DatasetRow | None:
    """Tenant- and project-scoped: a foreign or missing dataset is None."""
    row = (
        await conn.execute(
            select(
                datasets.c.id,
                datasets.c.schema_definition,
                datasets.c.schema_version,
            ).where(
                datasets.c.id == dataset_id,
                datasets.c.organization_id == organization_id,
                datasets.c.project_id == project_id,
            )
        )
    ).first()
    if row is None:
        return None
    return DatasetRow(row.id, row.schema_definition, row.schema_version)


def _advisory_key(dataset_id: uuid.UUID) -> int:
    # First 8 bytes as a signed bigint. A collision only means two datasets
    # share a lock, which costs a little concurrency and nothing else.
    return int.from_bytes(dataset_id.bytes[:8], "big", signed=True)


advisory_key = _advisory_key  # shared with the retention sweep (same per-dataset lock)


def _chunks(rows: list[dict], size: int = _INSERT_CHUNK) -> list[list[dict]]:
    return [rows[i : i + size] for i in range(0, len(rows), size)]


async def store_extraction(
    conn: AsyncConnection, key: RunKey, *, prepared: PreparedExtraction
) -> StoredExtraction:
    batch = prepared.batch
    await conn.execute(select(func.pg_advisory_xact_lock(_advisory_key(prepared.dataset_id))))

    current_schema = await conn.scalar(
        select(datasets.c.schema_version)
        .where(
            datasets.c.id == prepared.dataset_id,
            datasets.c.organization_id == key.organization_id,
        )
        .with_for_update(read=True)
    )
    if current_schema != prepared.schema_version:
        raise DatasetChanged

    latest: dict[str, tuple[int, str]] = {}
    keys = [r.key for r in batch.records]
    if keys:
        rows = await conn.execute(
            select(
                extracted_records.c.record_key,
                extracted_records.c.version,
                extracted_records.c.content_hash,
            )
            .where(
                extracted_records.c.dataset_id == prepared.dataset_id,
                extracted_records.c.organization_id == key.organization_id,
                extracted_records.c.record_key.in_(keys),
            )
            .order_by(extracted_records.c.record_key, extracted_records.c.version.desc())
            .distinct(extracted_records.c.record_key)
        )
        latest = {r.record_key: (r.version, r.content_hash) for r in rows}

    plan = plan_versions(batch.records, latest)
    now = datetime.now(UTC)
    new_rows = [
        {
            "id": uuid.uuid4(),
            "organization_id": key.organization_id,
            "dataset_id": prepared.dataset_id,
            "record_key": d.record.key,
            "version": d.version,
            "data": d.record.data,
            "content_hash": d.record.content_hash,
            "schema_version": prepared.schema_version,
            "scraper_version": prepared.scraper_version,
            "scrape_run_id": key.run_id,
            "scraper_id": prepared.scraper_id,
            "target_id": prepared.target_id,
            "source_url": prepared.source_url,
            "source_content_hash": batch.source_content_hash,
            "extracted_at": now,
        }
        for d in plan.decisions
        if d.action != UNCHANGED
    ]
    for chunk in _chunks(new_rows):
        await conn.execute(insert(extracted_records), chunk)

    failure_rows = [
        {
            "id": uuid.uuid4(),
            "organization_id": key.organization_id,
            "dataset_id": prepared.dataset_id,
            "scrape_run_id": key.run_id,
            "schema_version": prepared.schema_version,
            "record_index": f.index,
            "errors": [e.as_dict() for e in f.errors],
        }
        for f in batch.failures
    ]
    for chunk in _chunks(failure_rows):
        await conn.execute(insert(record_validation_failures), chunk)

    await _insert_run_extraction(conn, key, prepared, plan.created, plan.updated, plan.unchanged)
    return StoredExtraction(plan.created, plan.updated, plan.unchanged)


async def _insert_run_extraction(
    conn: AsyncConnection,
    key: RunKey,
    prepared: PreparedExtraction,
    created: int,
    updated: int,
    unchanged: int,
) -> None:
    batch = prepared.batch
    await conn.execute(
        insert(run_extractions).values(
            scrape_run_id=key.run_id,
            organization_id=key.organization_id,
            dataset_id=prepared.dataset_id,
            schema_version=prepared.schema_version,
            records_found=batch.records_found,
            records_invalid=batch.records_invalid,
            records_duplicate=batch.records_duplicate,
            records_unchanged=unchanged,
            records_created=created,
            records_updated=updated,
            failures_truncated=batch.failures_truncated,
            source_content_hash=batch.source_content_hash,
            source_content_length=batch.source_content_length,
        )
    )
