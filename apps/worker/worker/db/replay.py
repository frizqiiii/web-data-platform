"""Queries for replaying a retained raw document (Phase 8 stage 6, ADR-018 D9)."""

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from worker.db.tables import raw_documents, run_extractions, scrape_runs


@dataclass(frozen=True)
class ReplayDocument:
    id: uuid.UUID
    organization_id: uuid.UUID
    scrape_run_id: uuid.UUID
    bucket: str
    object_key: str
    status: str
    content_hash: str
    content_length: int
    content_type: str | None
    final_url: str | None  # the run's final URL (resolves relative links)


async def load_document(conn: AsyncConnection, doc_id: uuid.UUID) -> ReplayDocument | None:
    row = (
        await conn.execute(
            select(
                raw_documents.c.id,
                raw_documents.c.organization_id,
                raw_documents.c.scrape_run_id,
                raw_documents.c.bucket,
                raw_documents.c.object_key,
                raw_documents.c.status,
                raw_documents.c.content_hash,
                raw_documents.c.content_length,
                raw_documents.c.content_type,
                scrape_runs.c.final_url,
            )
            .select_from(
                raw_documents.join(scrape_runs, scrape_runs.c.id == raw_documents.c.scrape_run_id)
            )
            .where(raw_documents.c.id == doc_id)
        )
    ).first()
    if row is None:
        return None
    return ReplayDocument(
        id=row.id,
        organization_id=row.organization_id,
        scrape_run_id=row.scrape_run_id,
        bucket=row.bucket,
        object_key=row.object_key,
        status=row.status,
        content_hash=row.content_hash,
        content_length=row.content_length,
        content_type=row.content_type,
        final_url=row.final_url,
    )


async def has_extraction(conn: AsyncConnection, run_id: uuid.UUID) -> bool:
    found = await conn.scalar(
        select(run_extractions.c.scrape_run_id).where(run_extractions.c.scrape_run_id == run_id)
    )
    return found is not None
