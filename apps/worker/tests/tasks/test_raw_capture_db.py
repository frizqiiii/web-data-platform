"""Phase 8 stage 3 (ADR-018): raw document capture in the worker, real PostgreSQL.

Same approach as test_extraction_pipeline_db.py: rows are seeded through the
API's dispatch service, the engine is a SCRIPTED fake (SSRF protection blocks
loopback; no live website), PostgreSQL and the worker write path are real.
Object storage is the in-memory store (the S3 adapter has its own contract
suite against a real server).

    docker compose up -d postgres redis
    uv run alembic -c migrations/alembic.ini upgrade head
    uv run pytest apps/worker/tests/tasks/test_raw_capture_db.py -v
"""

import hashlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.core.database import AsyncSessionLocal
from app.models.dataset import Dataset
from app.models.dead_letter import DeadLetter
from app.models.extracted_record import ExtractedRecord
from app.models.organization import Organization
from app.models.project import Project
from app.models.raw_document import RawDocument
from app.models.run_extraction import RunExtraction
from app.models.scrape_run import ScrapeRun
from app.models.scraper import Scraper
from app.models.target import Target
from app.models.user import User
from app.services.dispatch_service import dispatch_job
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from worker.core.errors import ErrorCategory
from worker.core.execution import ExecutionContext, ExecutionError, ExecutionResult
from worker.engines.base import EngineAdapter
from worker.tasks import scrape as scrape_module
from worker.tasks.scrape import RunDisposition, execute_run

from packages.storage import (
    InMemoryObjectStore,
    StoragePermissionDenied,
    StorageUnavailable,
    raw_document_key,
)

pytestmark = pytest.mark.integration

SCHEMA = {
    "fields": {"sku": {"type": "string", "required": True}, "price": {"type": "number"}},
    "key_fields": ["sku"],
}
PAGE = b'<ul><li class="i"><b>A-1</b><i>5</i></li></ul>'


def _no_schedule(_run_id: uuid.UUID, _countdown: float) -> None:
    return None


def ok_result(body: bytes | None) -> ExecutionResult:
    return ExecutionResult(
        success=True,
        engine="HTTP",
        final_url="https://example.test/final",
        http_status=200,
        content_type="text/html; charset=utf-8",
        response_size_bytes=len(body or b""),
        duration_ms=7,
        safe_response_headers={},
        error=None,
        body=body,
    )


def http_error_result(body: bytes | None, *, retryable: bool = False) -> ExecutionResult:
    return ExecutionResult(
        success=False,
        engine="HTTP",
        final_url="https://example.test/final",
        http_status=503,
        content_type="text/html",
        response_size_bytes=len(body or b""),
        duration_ms=7,
        safe_response_headers={},
        error=ExecutionError(
            category=ErrorCategory.HTTP_ERROR,
            message="upstream returned HTTP 503",
            retryable=retryable,
        ),
        body=body,
    )


class ScriptedAdapter:
    def __init__(self, behaviour: Callable[[ExecutionContext], ExecutionResult]) -> None:
        self._behaviour = behaviour

    async def execute(self, context: ExecutionContext) -> ExecutionResult:
        return self._behaviour(context)


class ScriptedResolver:
    def __init__(self, adapter: EngineAdapter) -> None:
        self._adapter = adapter

    def resolve(self, engine: str) -> EngineAdapter:
        return self._adapter


@dataclass(frozen=True)
class World:
    organization_id: uuid.UUID
    dataset_id: uuid.UUID
    run_id: uuid.UUID
    job_id: uuid.UUID


async def seed(
    storage: dict[str, Any] | None, *, with_extraction: bool = False, max_attempts: int = 3
) -> World:
    suffix = uuid.uuid4().hex[:12]
    async with AsyncSessionLocal() as db:
        user = User(
            id=uuid.uuid4(),
            email=f"capture-{suffix}@wdp-test-mail.com",
            password_hash="not-a-real-hash",
            name="Capture Test",
        )
        org = Organization(id=uuid.uuid4(), name="Capture Org", slug=f"capture-org-{suffix}")
        db.add_all([user, org])
        await db.flush()
        project = Project(
            id=uuid.uuid4(),
            organization_id=org.id,
            name="P",
            slug=f"capture-proj-{suffix}",
            created_by=user.id,
        )
        db.add(project)
        await db.flush()
        dataset = Dataset(
            id=uuid.uuid4(),
            organization_id=org.id,
            project_id=project.id,
            name="Products",
            slug=f"products-{suffix}",
            schema_definition=SCHEMA,
            schema_version=1,
            created_by=user.id,
        )
        db.add(dataset)
        await db.flush()
        configuration: dict[str, Any] = {"timeout_seconds": 30}
        if storage is not None:
            configuration["storage"] = storage
        if with_extraction:
            configuration["extraction"] = {
                "dataset_id": str(dataset.id),
                "parser": "html",
                "record_selector": "li.i",
                "fields": {"sku": {"selector": "b"}, "price": {"selector": "i"}},
            }
        scraper = Scraper(
            id=uuid.uuid4(),
            project_id=project.id,
            name="S",
            slug=f"capture-scraper-{suffix}",
            engine="HTTP",
            configuration=configuration,
            credential_reference=None,
            status="ACTIVE",
            version=1,
            created_by=user.id,
        )
        db.add(scraper)
        await db.flush()
        db.add(Target(id=uuid.uuid4(), scraper_id=scraper.id, url=f"https://example.test/{suffix}"))
        await db.flush()
        dispatched = await dispatch_job(
            db,
            organization_id=org.id,
            scraper_id=scraper.id,
            requested_by=user.id,
            max_attempts=max_attempts,
        )
        await db.commit()
    return World(org.id, dataset.id, dispatched.run_ids[0], dispatched.job.id)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> InMemoryObjectStore:
    fake = InMemoryObjectStore(bucket="test-bucket")
    monkeypatch.setattr(scrape_module, "build_object_store", lambda: fake)
    return fake


async def run(run_id: uuid.UUID, result: ExecutionResult) -> RunDisposition:
    resolver = ScriptedResolver(ScriptedAdapter(lambda _c: result))
    return await execute_run(run_id, resolver=resolver, schedule=_no_schedule)


async def raw_doc(run_id: uuid.UUID) -> RawDocument | None:
    async with AsyncSessionLocal() as db:
        return (
            await db.execute(select(RawDocument).where(RawDocument.scrape_run_id == run_id))
        ).scalar_one_or_none()


async def run_row(run_id: uuid.UUID) -> ScrapeRun:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(ScrapeRun).where(ScrapeRun.id == run_id))).scalar_one()


async def count(model: Any, *where: Any) -> int:
    async with AsyncSessionLocal() as db:
        return int(await db.scalar(select(func.count()).select_from(model).where(*where)) or 0)


def approx_days(value: datetime, since: datetime, days: float) -> bool:
    return abs((value - since) - timedelta(days=days)) < timedelta(minutes=5)


# --- happy path --------------------------------------------------------------


@pytest.mark.asyncio
async def test_always_stores_the_document_and_marks_it_available(
    store: InMemoryObjectStore,
) -> None:
    w = await seed({"retain": "always"})
    assert await run(w.run_id, ok_result(PAGE)) is RunDisposition.SUCCEEDED

    doc = await raw_doc(w.run_id)
    assert doc is not None
    key = raw_document_key(w.organization_id, w.run_id)
    assert (doc.status, doc.object_key, doc.bucket) == ("AVAILABLE", key, "test-bucket")
    assert doc.organization_id == w.organization_id
    assert doc.storage_provider == "memory"
    assert doc.content_hash == hashlib.sha256(PAGE).hexdigest()
    assert doc.content_length == len(PAGE)
    assert doc.content_type == "text/html; charset=utf-8"
    assert doc.stored_at is not None and doc.deleted_at is None and doc.deletion_attempts == 0
    assert doc.retention_until is not None
    assert approx_days(doc.retention_until, doc.stored_at, 30)  # platform default
    assert store.keys == [key]
    assert (await store.get_object(key, max_bytes=10_000)).body == PAGE
    assert (await run_row(w.run_id)).status == "SUCCEEDED"


@pytest.mark.asyncio
async def test_per_scraper_retention_and_the_platform_cap(store: InMemoryObjectStore) -> None:
    short = await seed({"retain": "always", "retention_days": 7})
    await run(short.run_id, ok_result(PAGE))
    doc = await raw_doc(short.run_id)
    assert doc is not None and doc.stored_at is not None and doc.retention_until is not None
    assert approx_days(doc.retention_until, doc.stored_at, 7)

    # Written straight into the configuration (the API would have refused it).
    over = await seed({"retain": "always", "retention_days": 4000})
    await run(over.run_id, ok_result(PAGE))
    doc = await raw_doc(over.run_id)
    assert doc is not None and doc.stored_at is not None and doc.retention_until is not None
    assert approx_days(doc.retention_until, doc.stored_at, 365)


@pytest.mark.asyncio
@pytest.mark.parametrize("storage", [None, {"retain": "off"}, {"retain": "on_failure"}])
async def test_nothing_is_stored_when_the_policy_does_not_ask_for_it(
    store: InMemoryObjectStore, storage: dict[str, Any] | None
) -> None:
    w = await seed(storage)
    assert await run(w.run_id, ok_result(PAGE)) is RunDisposition.SUCCEEDED
    assert await raw_doc(w.run_id) is None
    assert store.keys == []


@pytest.mark.asyncio
async def test_a_run_without_a_body_stores_nothing_and_is_unaffected(
    store: InMemoryObjectStore,
) -> None:
    w = await seed({"retain": "always"})
    assert await run(w.run_id, ok_result(None)) is RunDisposition.SUCCEEDED
    assert await raw_doc(w.run_id) is None and store.keys == []


@pytest.mark.asyncio
async def test_always_with_extraction_commits_records_and_document_together(
    store: InMemoryObjectStore,
) -> None:
    w = await seed({"retain": "always"}, with_extraction=True)
    assert await run(w.run_id, ok_result(PAGE)) is RunDisposition.SUCCEEDED
    doc = await raw_doc(w.run_id)
    assert doc is not None and doc.status == "AVAILABLE"
    assert await count(ExtractedRecord, ExtractedRecord.dataset_id == w.dataset_id) == 1
    assert await count(RunExtraction, RunExtraction.scrape_run_id == w.run_id) == 1
    assert doc.content_hash == hashlib.sha256(PAGE).hexdigest()


# --- failed runs ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("retain", ["on_failure", "always"])
async def test_a_failing_response_is_kept_and_its_run_still_fails(
    store: InMemoryObjectStore, retain: str
) -> None:
    w = await seed({"retain": retain})
    assert await run(w.run_id, http_error_result(b"<h1>503</h1>")) is RunDisposition.FAILED
    doc = await raw_doc(w.run_id)
    assert doc is not None and doc.status == "AVAILABLE"
    assert (await store.get_object(doc.object_key, max_bytes=1000)).body == b"<h1>503</h1>"
    run_ = await run_row(w.run_id)
    assert (run_.status, run_.error_category) == ("FAILED", "HTTP_ERROR")
    assert await count(DeadLetter, DeadLetter.run_id == w.run_id) == 1


@pytest.mark.asyncio
async def test_a_failed_run_that_will_retry_keeps_its_document_and_the_retry_is_separate(
    store: InMemoryObjectStore,
) -> None:
    w = await seed({"retain": "on_failure"})
    outcome = await run(w.run_id, http_error_result(b"busy", retryable=True))
    assert outcome is RunDisposition.RETRY_SCHEDULED
    doc = await raw_doc(w.run_id)
    assert doc is not None and doc.status == "AVAILABLE"
    assert await count(ScrapeRun, ScrapeRun.job_id == w.job_id, ScrapeRun.status == "QUEUED") == 1
    assert await count(RawDocument, RawDocument.organization_id == w.organization_id) == 1


@pytest.mark.asyncio
async def test_on_failure_keeps_the_document_when_extraction_cannot_process_it(
    store: InMemoryObjectStore,
) -> None:
    w = await seed({"retain": "on_failure"}, with_extraction=True)
    # A page without records (layout changed): the pipeline fails the run, the document is kept.
    changed = b"<html><body><p>layout changed</p></body></html>"
    assert await run(w.run_id, ok_result(changed)) is RunDisposition.FAILED
    assert (await run_row(w.run_id)).error_category == "PARSER_FAILURE"
    doc = await raw_doc(w.run_id)
    assert doc is not None and doc.status == "AVAILABLE"
    assert await count(ExtractedRecord, ExtractedRecord.dataset_id == w.dataset_id) == 0


# --- storage failures ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_unavailable_storage_fails_a_would_be_success_and_retries(
    store: InMemoryObjectStore,
) -> None:
    w = await seed({"retain": "always"}, with_extraction=True)
    store.fail_next("put", StorageUnavailable("down"))
    assert await run(w.run_id, ok_result(PAGE)) is RunDisposition.RETRY_SCHEDULED

    run_ = await run_row(w.run_id)
    assert (run_.status, run_.error_category, run_.error_retryable) == (
        "FAILED",
        "CONNECTION_FAILURE",
        True,
    )
    assert run_.http_status == 200  # fetch metadata survives
    assert await count(ScrapeRun, ScrapeRun.job_id == w.job_id, ScrapeRun.status == "QUEUED") == 1
    # nothing half-done: no records, no summary; the PENDING row waits for the reconciler
    assert await count(ExtractedRecord, ExtractedRecord.dataset_id == w.dataset_id) == 0
    assert await count(RunExtraction, RunExtraction.scrape_run_id == w.run_id) == 0
    doc = await raw_doc(w.run_id)
    assert doc is not None and doc.status == "PENDING" and doc.stored_at is None
    assert store.keys == []


@pytest.mark.asyncio
async def test_a_permission_error_is_terminal_and_leaks_nothing(
    store: InMemoryObjectStore,
) -> None:
    w = await seed({"retain": "always"})
    store.fail_next("put", StoragePermissionDenied("AKIA-SECRET-KEY denied"))
    assert await run(w.run_id, ok_result(PAGE)) is RunDisposition.FAILED
    run_ = await run_row(w.run_id)
    assert (run_.error_category, run_.error_retryable) == ("INTERNAL_ERROR", False)
    assert "StoragePermissionDenied" in (run_.error_message or "")
    assert "AKIA" not in (run_.error_message or "")
    assert await count(DeadLetter, DeadLetter.run_id == w.run_id) == 1


@pytest.mark.asyncio
async def test_storage_failure_never_masks_a_run_that_already_failed(
    store: InMemoryObjectStore,
) -> None:
    w = await seed({"retain": "on_failure"})
    store.fail_next("put", StorageUnavailable("down"))
    assert await run(w.run_id, http_error_result(b"oops")) is RunDisposition.FAILED
    run_ = await run_row(w.run_id)
    assert (run_.error_category, run_.http_status) == ("HTTP_ERROR", 503)
    doc = await raw_doc(w.run_id)
    assert doc is not None and doc.status == "PENDING"


@pytest.mark.asyncio
async def test_a_scraper_that_wants_capture_fails_loudly_when_storage_is_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scrape_module, "build_object_store", lambda: None)
    w = await seed({"retain": "always"})
    assert await run(w.run_id, ok_result(PAGE)) is RunDisposition.FAILED
    run_ = await run_row(w.run_id)
    assert (run_.error_category, run_.error_retryable) == ("VALIDATION_ERROR", False)
    assert "not configured" in (run_.error_message or "")
    assert await raw_doc(w.run_id) is None


@pytest.mark.asyncio
async def test_a_bookkeeping_failure_keeps_the_runs_real_outcome(
    store: InMemoryObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("secret-detail-must-not-leak")

    monkeypatch.setattr(scrape_module, "mark_available", boom)
    w = await seed({"retain": "always"})
    assert await run(w.run_id, ok_result(PAGE)) is RunDisposition.SUCCEEDED
    assert (await run_row(w.run_id)).status == "SUCCEEDED"
    doc = await raw_doc(w.run_id)
    # The object exists and its row is PENDING: exactly what the reconciler resolves.
    assert doc is not None and doc.status == "PENDING"
    assert store.keys == [doc.object_key]


# --- idempotency / isolation / constraints ----------------------------------------------


@pytest.mark.asyncio
async def test_a_redelivered_message_never_captures_twice(store: InMemoryObjectStore) -> None:
    w = await seed({"retain": "always"})
    first = await run(w.run_id, ok_result(PAGE))
    second = await run(w.run_id, ok_result(PAGE))
    assert (first, second) == (RunDisposition.SUCCEEDED, RunDisposition.SKIPPED)
    assert await count(RawDocument, RawDocument.scrape_run_id == w.run_id) == 1
    assert len(store.keys) == 1


@pytest.mark.asyncio
async def test_documents_stay_inside_their_organization(store: InMemoryObjectStore) -> None:
    a = await seed({"retain": "always"})
    b = await seed({"retain": "always"})
    await run(a.run_id, ok_result(b"A" + PAGE))
    await run(b.run_id, ok_result(b"B" + PAGE))
    assert await count(RawDocument, RawDocument.organization_id == a.organization_id) == 1
    assert await count(RawDocument, RawDocument.organization_id == b.organization_id) == 1
    assert all(
        f"orgs/{a.organization_id}/" in k or f"orgs/{b.organization_id}/" in k for k in store.keys
    )
    doc_a = await raw_doc(a.run_id)
    assert doc_a is not None and str(a.organization_id) in doc_a.object_key
    assert str(b.organization_id) not in doc_a.object_key


def _row(w: World, **over: Any) -> RawDocument:
    run_id = over.pop("scrape_run_id", w.run_id)
    values: dict[str, Any] = {
        "organization_id": w.organization_id,
        "scrape_run_id": run_id,
        "storage_provider": "memory",
        "bucket": "b",
        "object_key": raw_document_key(w.organization_id, run_id),
        "content_hash": "a" * 64,
        "content_length": 1,
        "status": "PENDING",
    }
    values.update(over)
    return RawDocument(**values)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        {"content_hash": "short"},
        {"content_length": -1},
        {"status": "UNKNOWN"},
        {"status": "AVAILABLE"},  # AVAILABLE requires stored_at
        {"status": "DELETED"},  # DELETED requires deleted_at
        {"deletion_attempts": -1},
    ],
)
async def test_database_rejects_malformed_document_rows(bad: dict[str, Any]) -> None:
    w = await seed(None)
    async with AsyncSessionLocal() as db:
        db.add(_row(w, **bad))
        with pytest.raises(IntegrityError):
            await db.commit()


@pytest.mark.asyncio
async def test_database_allows_one_document_per_run_only() -> None:
    w = await seed(None)
    async with AsyncSessionLocal() as db:
        db.add(_row(w))
        await db.commit()
    async with AsyncSessionLocal() as db:
        db.add(_row(w, object_key="orgs/other"))
        with pytest.raises(IntegrityError):
            await db.commit()


@pytest.mark.asyncio
async def test_a_run_with_a_document_cannot_be_deleted() -> None:
    w = await seed(None)
    async with AsyncSessionLocal() as db:
        db.add(_row(w, status="AVAILABLE", stored_at=datetime.now(UTC)))
        await db.commit()
    async with AsyncSessionLocal() as db:
        run_ = (await db.execute(select(ScrapeRun).where(ScrapeRun.id == w.run_id))).scalar_one()
        await db.delete(run_)
        with pytest.raises(IntegrityError):  # FK RESTRICT (ADR-018 D3)
            await db.commit()
