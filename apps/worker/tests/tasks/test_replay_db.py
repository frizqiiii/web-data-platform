"""Phase 8 stage 6 (ADR-018 D9): replay of a retained raw document, real PostgreSQL.

In-memory object store (the real-S3 path is in test_capture_e2e.py). Executed 2026-12-08
(970 passed, 6 skipped in the full run).

    uv run pytest apps/worker/tests/tasks/test_replay_db.py -v
"""

import asyncio
import uuid

import pytest
from app.core.database import AsyncSessionLocal
from app.models.audit_log import AuditLog
from app.models.extracted_record import ExtractedRecord
from app.models.run_extraction import RunExtraction
from app.models.scrape_run import ScrapeRun
from retention_helpers import (
    add_doc,
    cleanup_retention_data,  # noqa: F401  (fixture)
    doc,
    extraction_config,
    new_store,
    seed_world,
    set_scraper,
)
from sqlalchemy import func, select
from worker.tasks import replay as replay_module
from worker.tasks.replay import ReplayOutcome, replay

from packages.storage import StorageUnavailable

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("cleanup_retention_data")]

PAGE = b'<ul><li class="i"><b>A-1</b></li><li class="i"><b>A-2</b></li></ul>'
NOTHING = b"<p>no list here</p>"


async def _setup(body: bytes = PAGE, *, run_status: str = "FAILED", **doc_kwargs):  # type: ignore[no-untyped-def]
    """A retained document of a run that has no extraction summary yet."""
    world, store = await seed_world(), new_store()
    doc_id, key = await add_doc(
        world, store, retention_days=30, body=body, run_status=run_status, **doc_kwargs
    )
    return world, store, doc_id, key


async def _count(model, *where) -> int:  # type: ignore[no-untyped-def]
    async with AsyncSessionLocal() as db:
        return int(await db.scalar(select(func.count()).select_from(model).where(*where)) or 0)


@pytest.mark.asyncio
async def test_replay_stores_records_for_the_run_once_with_the_current_rules() -> None:
    world, store, doc_id, _ = await _setup()
    # The scraper's rules were fixed after the run: its version moved on.
    await set_scraper(world, configuration=extraction_config(world), version=2)

    result = await replay(doc_id, store=store)

    assert result.outcome is ReplayOutcome.STORED and result.created == 2
    row = await doc(doc_id)
    async with AsyncSessionLocal() as db:
        records = (
            await db.scalars(
                select(ExtractedRecord).where(ExtractedRecord.dataset_id == world.dataset_id)
            )
        ).all()
        run = (await db.scalars(select(ScrapeRun).where(ScrapeRun.id == row.scrape_run_id))).one()
    assert sorted(r.record_key for r in records) == ['["A-1"]', '["A-2"]']
    assert {r.scrape_run_id for r in records} == {row.scrape_run_id}
    assert {r.scraper_version for r in records} == {2}  # the version that processed it
    assert run.status == "FAILED"  # the run's own outcome is not rewritten
    assert await _count(RunExtraction, RunExtraction.scrape_run_id == row.scrape_run_id) == 1
    assert row.status == "AVAILABLE"
    async with AsyncSessionLocal() as db:
        audits = (
            await db.scalars(
                select(AuditLog).where(
                    AuditLog.action == "RAW_DOCUMENT_REPLAYED", AuditLog.resource_id == str(doc_id)
                )
            )
        ).all()
    assert len(audits) == 1
    assert (audits[0].metadata_ or {})["records_created"] == 2
    assert audits[0].organization_id == world.organization_id


@pytest.mark.asyncio
async def test_a_run_is_replayed_at_most_once() -> None:
    world, store, doc_id, _ = await _setup()
    await set_scraper(world, configuration=extraction_config(world), version=2)
    assert (await replay(doc_id, store=store)).outcome is ReplayOutcome.STORED
    again = await replay(doc_id, store=store)
    assert again.outcome is ReplayOutcome.ALREADY_EXTRACTED
    assert await _count(ExtractedRecord, ExtractedRecord.dataset_id == world.dataset_id) == 2


@pytest.mark.asyncio
async def test_concurrent_replays_store_exactly_once() -> None:
    world, store, doc_id, _ = await _setup()
    await set_scraper(world, configuration=extraction_config(world), version=2)
    results = await asyncio.gather(replay(doc_id, store=store), replay(doc_id, store=store))
    assert sorted(r.outcome.value for r in results) == ["ALREADY_EXTRACTED", "STORED"]
    assert await _count(ExtractedRecord, ExtractedRecord.dataset_id == world.dataset_id) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["PENDING", "DELETING", "DELETED", "MISSING"])
async def test_only_available_documents_are_replayed(status: str) -> None:
    world, store, doc_id, _ = await _setup(status=status)
    await set_scraper(world, configuration=extraction_config(world), version=2)
    assert (await replay(doc_id, store=store)).outcome is ReplayOutcome.NOT_AVAILABLE
    assert await _count(ExtractedRecord, ExtractedRecord.dataset_id == world.dataset_id) == 0


@pytest.mark.asyncio
async def test_document_of_another_bucket_is_not_read() -> None:
    world, store, doc_id, _ = await _setup(bucket="some-other-bucket")
    await set_scraper(world, configuration=extraction_config(world), version=2)
    assert (await replay(doc_id, store=store)).outcome is ReplayOutcome.NOT_AVAILABLE
    assert "get" not in store.calls


@pytest.mark.asyncio
async def test_unknown_document_and_unconfigured_storage(monkeypatch: pytest.MonkeyPatch) -> None:
    store = new_store()
    assert (await replay(uuid.uuid4(), store=store)).outcome is ReplayOutcome.NOT_FOUND
    monkeypatch.setattr(replay_module, "build_object_store", lambda: None)
    assert (await replay(uuid.uuid4())).outcome is ReplayOutcome.STORAGE_NOT_CONFIGURED


@pytest.mark.asyncio
async def test_scraper_without_extraction_rules_is_not_replayable() -> None:
    _, store, doc_id, _ = await _setup()
    assert (await replay(doc_id, store=store)).outcome is ReplayOutcome.NOT_CONFIGURED


@pytest.mark.asyncio
async def test_inactive_scraper_is_refused() -> None:
    world, store, doc_id, _ = await _setup()
    await set_scraper(world, configuration=extraction_config(world), status="DISABLED")
    result = await replay(doc_id, store=store)
    assert result.outcome is ReplayOutcome.CONTEXT_FAILED
    assert result.detail == "ScraperNotActive"


@pytest.mark.asyncio
async def test_a_document_that_still_cannot_be_parsed_writes_nothing() -> None:
    world, store, doc_id, _ = await _setup(body=NOTHING)
    await set_scraper(world, configuration=extraction_config(world), version=2)
    result = await replay(doc_id, store=store)
    assert result.outcome is ReplayOutcome.PROCESSING_FAILED
    assert result.detail == "PARSER_FAILURE"
    assert await _count(ExtractedRecord, ExtractedRecord.dataset_id == world.dataset_id) == 0
    assert await _count(RunExtraction, RunExtraction.organization_id == world.organization_id) == 0


@pytest.mark.asyncio
async def test_storage_problems_are_outcomes_not_exceptions() -> None:
    world, store, doc_id, key = await _setup()
    await set_scraper(world, configuration=extraction_config(world), version=2)

    store.fail_next("get", StorageUnavailable("down"))
    assert (await replay(doc_id, store=store)).outcome is ReplayOutcome.STORAGE_UNAVAILABLE

    store.corrupt(key, b"tampered bytes")
    assert (await replay(doc_id, store=store)).outcome is ReplayOutcome.INTEGRITY_FAILED

    await store.delete_object(key)
    assert (await replay(doc_id, store=store)).outcome is ReplayOutcome.OBJECT_MISSING
    assert await _count(ExtractedRecord, ExtractedRecord.dataset_id == world.dataset_id) == 0


@pytest.mark.asyncio
async def test_a_dataset_schema_change_during_replay_is_reported_not_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worker.db.extraction import DatasetChanged

    world, store, doc_id, _ = await _setup()
    await set_scraper(world, configuration=extraction_config(world), version=2)

    async def boom(*_a: object, **_k: object) -> None:
        raise DatasetChanged

    monkeypatch.setattr(replay_module, "store_extraction", boom)
    assert (await replay(doc_id, store=store)).outcome is ReplayOutcome.DATASET_CHANGED
    assert await _count(ExtractedRecord, ExtractedRecord.dataset_id == world.dataset_id) == 0
