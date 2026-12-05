"""Phase 7 stage 4 (ADR-016): worker extraction + atomic storage, real PostgreSQL.

"Data integrity tests pass" is the Phase 7 acceptance criterion. Same
approach as test_scrape_task_db.py: rows are seeded through the API's
dispatch service, engine adapters are SCRIPTED fakes (SSRF protection blocks
loopback; no live website, section 79). The pipeline, the worker write path
and PostgreSQL are real.

    docker compose up -d postgres redis
    uv run alembic -c migrations/alembic.ini upgrade head
    uv run pytest apps/worker/tests/tasks/test_extraction_pipeline_db.py -v
"""

import asyncio
import hashlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import pytest
from app.core.database import AsyncSessionLocal
from app.models.dataset import Dataset
from app.models.dead_letter import DeadLetter
from app.models.extracted_record import ExtractedRecord
from app.models.organization import Organization
from app.models.project import Project
from app.models.record_validation_failure import RecordValidationFailure
from app.models.run_extraction import RunExtraction
from app.models.scrape_run import ScrapeRun
from app.models.scraper import Scraper
from app.models.target import Target
from app.models.user import User
from app.services.dispatch_service import dispatch_job
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from worker.core.execution import ExecutionContext, ExecutionResult
from worker.engines.base import EngineAdapter
from worker.tasks import scrape as scrape_module
from worker.tasks.scrape import RunDisposition, execute_run

pytestmark = pytest.mark.integration

SCHEMA = {
    "fields": {
        "sku": {"type": "string", "required": True},
        "price": {"type": "number"},
    },
    "key_fields": ["sku"],
}


def _no_schedule(_run_id: uuid.UUID, _countdown: float) -> None:
    return None


def page(items: list[tuple[str, str]]) -> bytes:
    rows = "".join(f'<li class="i"><b>{s}</b><i>{p}</i></li>' for s, p in items)
    return f"<html><body><ul>{rows}</ul></body></html>".encode()


def html_result(body: bytes | None, *, url: str = "https://example.test/final") -> ExecutionResult:
    return ExecutionResult(
        success=True,
        engine="HTTP",
        final_url=url,
        http_status=200,
        content_type="text/html; charset=utf-8",
        response_size_bytes=len(body or b""),
        duration_ms=7,
        safe_response_headers={"Content-Type": "text/html"},
        error=None,
        body=body,
    )


class ScriptedAdapter:
    def __init__(self, behaviour: Callable[[ExecutionContext], ExecutionResult]) -> None:
        self._behaviour = behaviour
        self.calls: list[ExecutionContext] = []

    async def execute(self, context: ExecutionContext) -> ExecutionResult:
        self.calls.append(context)
        return self._behaviour(context)


class ScriptedResolver:
    def __init__(self, adapter: EngineAdapter) -> None:
        self._adapter = adapter

    def resolve(self, engine: str) -> EngineAdapter:
        return self._adapter


@dataclass(frozen=True)
class World:
    organization_id: uuid.UUID
    project_id: uuid.UUID
    user_id: uuid.UUID
    scraper_id: uuid.UUID
    dataset_id: uuid.UUID
    target_ids: list[uuid.UUID]
    job_id: uuid.UUID
    run_ids: list[uuid.UUID]


def extraction_config(dataset_id: uuid.UUID) -> dict[str, Any]:
    return {
        "dataset_id": str(dataset_id),
        "parser": "html",
        "record_selector": "li.i",
        "fields": {"sku": {"selector": "b"}, "price": {"selector": "i"}},
    }


async def seed(
    *,
    targets: int = 1,
    extraction_dataset: uuid.UUID | None = None,
    with_extraction: bool = True,
    max_attempts: int = 3,
) -> World:
    """`extraction_dataset` overrides the dataset id the scraper points at
    (to test missing / foreign datasets)."""
    suffix = uuid.uuid4().hex[:12]
    async with AsyncSessionLocal() as db:
        user = User(
            id=uuid.uuid4(),
            email=f"extract-{suffix}@wdp-test-mail.com",
            password_hash="not-a-real-hash",
            name="Extraction Test",
        )
        org = Organization(id=uuid.uuid4(), name="Extract Org", slug=f"extract-org-{suffix}")
        db.add_all([user, org])
        await db.flush()
        project = Project(
            id=uuid.uuid4(),
            organization_id=org.id,
            name="P",
            slug=f"extract-proj-{suffix}",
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
        if with_extraction:
            configuration["extraction"] = extraction_config(extraction_dataset or dataset.id)
        scraper = Scraper(
            id=uuid.uuid4(),
            project_id=project.id,
            name="S",
            slug=f"extract-scraper-{suffix}",
            engine="HTTP",
            configuration=configuration,
            credential_reference=None,
            status="ACTIVE",
            version=1,
            created_by=user.id,
        )
        db.add(scraper)
        await db.flush()
        target_rows = [
            Target(id=uuid.uuid4(), scraper_id=scraper.id, url=f"https://example.test/{suffix}/{i}")
            for i in range(targets)
        ]
        db.add_all(target_rows)
        await db.flush()
        result = await dispatch_job(
            db,
            organization_id=org.id,
            scraper_id=scraper.id,
            requested_by=user.id,
            max_attempts=max_attempts,
        )
        await db.commit()
    return World(
        org.id,
        project.id,
        user.id,
        scraper.id,
        dataset.id,
        [t.id for t in target_rows],
        result.job.id,
        result.run_ids,
    )


async def redispatch(w: World) -> uuid.UUID:
    """A new job (and run) for the same scraper, like a schedule firing again."""
    async with AsyncSessionLocal() as db:
        result = await dispatch_job(
            db,
            organization_id=w.organization_id,
            scraper_id=w.scraper_id,
            requested_by=w.user_id,
            max_attempts=3,
        )
        await db.commit()
    return result.run_ids[0]


async def run_with(
    run_id: uuid.UUID, body: bytes | None, *, url: str = "https://example.test/final"
) -> RunDisposition:
    adapter = ScriptedAdapter(lambda _c: html_result(body, url=url))
    return await execute_run(run_id, resolver=ScriptedResolver(adapter), schedule=_no_schedule)


async def run_page(w: World, items: list[tuple[str, str]], *, first: bool = False) -> uuid.UUID:
    run_id = w.run_ids[0] if first else await redispatch(w)
    assert await run_with(run_id, page(items)) is RunDisposition.SUCCEEDED
    return run_id


async def records(dataset_id: uuid.UUID) -> list[ExtractedRecord]:
    async with AsyncSessionLocal() as db:
        rows = await db.scalars(
            select(ExtractedRecord)
            .where(ExtractedRecord.dataset_id == dataset_id)
            .order_by(ExtractedRecord.record_key, ExtractedRecord.version)
        )
        return list(rows)


async def summary(run_id: uuid.UUID) -> RunExtraction:
    async with AsyncSessionLocal() as db:
        return (
            await db.execute(select(RunExtraction).where(RunExtraction.scrape_run_id == run_id))
        ).scalar_one()


async def summary_or_none(run_id: uuid.UUID) -> RunExtraction | None:
    async with AsyncSessionLocal() as db:
        return (
            await db.execute(select(RunExtraction).where(RunExtraction.scrape_run_id == run_id))
        ).scalar_one_or_none()


async def run_row(run_id: uuid.UUID) -> ScrapeRun:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(ScrapeRun).where(ScrapeRun.id == run_id))).scalar_one()


async def count(model: Any, *where: Any) -> int:
    async with AsyncSessionLocal() as db:
        return int(await db.scalar(select(func.count()).select_from(model).where(*where)) or 0)


def counts(s: RunExtraction) -> tuple[int, int, int, int, int, int]:
    return (
        s.records_found,
        s.records_created,
        s.records_updated,
        s.records_unchanged,
        s.records_duplicate,
        s.records_invalid,
    )


# --- happy path + lineage ---------------------------------------------------


@pytest.mark.asyncio
async def test_success_stores_records_with_full_lineage() -> None:
    w = await seed()
    body = page([("A-1", "1,299.50"), ("A-2", "5")])
    assert await run_with(w.run_ids[0], body) is RunDisposition.SUCCEEDED

    rows = await records(w.dataset_id)
    assert [(r.record_key, r.version) for r in rows] == [('["A-1"]', 1), ('["A-2"]', 1)]
    assert rows[0].data == {"sku": "A-1", "price": "1299.5"}
    for r in rows:
        assert r.organization_id == w.organization_id
        assert r.schema_version == 1 and r.scraper_version == 1
        assert r.scrape_run_id == w.run_ids[0]
        assert r.scraper_id == w.scraper_id and r.target_id == w.target_ids[0]
        assert r.source_url == "https://example.test/final"
        assert r.source_content_hash == hashlib.sha256(body).hexdigest()
        assert len(r.content_hash) == 64 and r.extracted_at is not None

    s = await summary(w.run_ids[0])
    assert counts(s) == (2, 2, 0, 0, 0, 0)
    assert s.source_content_hash == hashlib.sha256(body).hexdigest()
    assert s.source_content_length == len(body)
    assert s.failures_truncated is False
    assert (await run_row(w.run_ids[0])).status == "SUCCEEDED"


@pytest.mark.asyncio
async def test_scraper_without_extraction_stores_nothing_and_behaves_as_before() -> None:
    w = await seed(with_extraction=False)
    assert await run_with(w.run_ids[0], None) is RunDisposition.SUCCEEDED
    assert await count(ExtractedRecord, ExtractedRecord.dataset_id == w.dataset_id) == 0
    assert await summary_or_none(w.run_ids[0]) is None


# --- versioning (ADR-016 D2) ------------------------------------------------


@pytest.mark.asyncio
async def test_rerunning_the_same_document_creates_nothing() -> None:
    w = await seed()
    items = [("A", "1"), ("B", "2")]
    await run_page(w, items, first=True)
    second = await run_page(w, items)

    assert await count(ExtractedRecord, ExtractedRecord.dataset_id == w.dataset_id) == 2
    assert counts(await summary(second)) == (2, 0, 0, 2, 0, 0)


@pytest.mark.asyncio
async def test_changed_content_adds_a_version_only_for_the_changed_record() -> None:
    w = await seed()
    await run_page(w, [("A", "1"), ("B", "2")], first=True)
    second = await run_page(w, [("A", "1"), ("B", "3")])

    got = [(r.record_key, r.version, r.data["price"]) for r in await records(w.dataset_id)]
    assert got == [('["A"]', 1, "1"), ('["B"]', 1, "2"), ('["B"]', 2, "3")]
    assert counts(await summary(second)) == (2, 0, 1, 1, 0, 0)


@pytest.mark.asyncio
async def test_a_b_a_is_stored_as_three_versions() -> None:
    w = await seed()
    await run_page(w, [("A", "1")], first=True)
    await run_page(w, [("A", "2")])
    await run_page(w, [("A", "1")])
    last = await run_page(w, [("A", "1")])  # same as latest: no new version

    rows = await records(w.dataset_id)
    assert [(r.version, r.data["price"]) for r in rows] == [(1, "1"), (2, "2"), (3, "1")]
    assert counts(await summary(last)) == (1, 0, 0, 1, 0, 0)


@pytest.mark.asyncio
async def test_equivalent_formatting_is_not_a_change() -> None:
    w = await seed()
    await run_page(w, [("A", "1.50")], first=True)
    again = await run_page(w, [("A", " 1.500 ")])
    assert counts(await summary(again)) == (1, 0, 0, 1, 0, 0)


# --- validation, duplicates, truncation -------------------------------------


@pytest.mark.asyncio
async def test_invalid_records_are_counted_and_stored_without_values() -> None:
    w = await seed()
    run = await run_page(w, [("A", "1"), ("", "2"), ("B", "SECRET-NOT-A-NUMBER")], first=True)
    s = await summary(run)
    assert counts(s) == (3, 1, 0, 0, 0, 2)
    async with AsyncSessionLocal() as db:
        failures = list(
            await db.scalars(
                select(RecordValidationFailure)
                .where(RecordValidationFailure.scrape_run_id == run)
                .order_by(RecordValidationFailure.record_index)
            )
        )
    assert [(f.record_index, f.errors) for f in failures] == [
        (1, [{"path": "$.sku", "code": "required"}]),
        (2, [{"path": "$.price", "code": "invalid_format"}]),
    ]
    assert all(f.schema_version == 1 for f in failures)
    assert "SECRET" not in repr([f.errors for f in failures])
    assert (await run_row(run)).status == "SUCCEEDED"


@pytest.mark.asyncio
async def test_duplicates_inside_one_document() -> None:
    w = await seed()
    run = await run_page(w, [("A", "1"), ("A", "1.0"), ("A", "9"), ("B", "2")], first=True)
    # exact repeat -> duplicate; conflicting repeat -> invalid; first wins
    assert counts(await summary(run)) == (4, 2, 0, 0, 1, 1)
    assert [r.data["price"] for r in await records(w.dataset_id) if r.record_key == '["A"]'] == [
        "1"
    ]


@pytest.mark.asyncio
async def test_failure_rows_are_capped_but_counts_are_exact() -> None:
    w = await seed()
    run = await run_page(w, [(f"S{i}", "x") for i in range(150)], first=True)
    s = await summary(run)
    assert counts(s) == (150, 0, 0, 0, 0, 150)
    assert s.failures_truncated is True
    assert await count(RecordValidationFailure, RecordValidationFailure.scrape_run_id == run) == 100
    assert await count(ExtractedRecord, ExtractedRecord.dataset_id == w.dataset_id) == 0
    assert (await run_row(run)).status == "SUCCEEDED"


@pytest.mark.asyncio
async def test_counters_always_balance() -> None:
    w = await seed()
    run = await run_page(
        w, [("A", "1"), ("A", "1"), ("A", "2"), ("", "1"), ("B", "q"), ("C", "3")], first=True
    )
    s = await summary(run)
    assert s.records_found == (
        s.records_invalid
        + s.records_duplicate
        + s.records_unchanged
        + s.records_created
        + s.records_updated
    )


# --- failures never leave partial data --------------------------------------


@pytest.mark.asyncio
async def test_unusable_document_fails_the_run_and_stores_nothing() -> None:
    w = await seed()
    disposition = await run_with(w.run_ids[0], b"<html><body><p>layout changed</p></body></html>")
    assert disposition is RunDisposition.FAILED
    run = await run_row(w.run_ids[0])
    assert (run.status, run.error_category, run.error_retryable) == (
        "FAILED",
        "PARSER_FAILURE",
        False,
    )
    assert "records_not_found" in (run.error_message or "")
    assert run.http_status == 200  # the fetch metadata is kept
    assert await count(ExtractedRecord, ExtractedRecord.dataset_id == w.dataset_id) == 0
    assert await summary_or_none(w.run_ids[0]) is None
    assert await count(DeadLetter, DeadLetter.run_id == w.run_ids[0]) == 1


@pytest.mark.asyncio
async def test_missing_dataset_fails_without_storing() -> None:
    w = await seed(extraction_dataset=uuid.uuid4())
    assert await run_with(w.run_ids[0], page([("A", "1")])) is RunDisposition.FAILED
    run = await run_row(w.run_ids[0])
    assert (run.error_category, run.error_retryable) == ("VALIDATION_ERROR", False)
    assert await summary_or_none(w.run_ids[0]) is None


@pytest.mark.asyncio
async def test_another_tenants_dataset_is_never_written_to() -> None:
    other = await seed()
    w = await seed(extraction_dataset=other.dataset_id)
    assert await run_with(w.run_ids[0], page([("A", "1")])) is RunDisposition.FAILED
    run = await run_row(w.run_ids[0])
    assert run.error_category == "VALIDATION_ERROR"
    assert "not found" in (run.error_message or "")
    assert await count(ExtractedRecord, ExtractedRecord.dataset_id == other.dataset_id) == 0
    assert await count(RunExtraction, RunExtraction.dataset_id == other.dataset_id) == 0


@pytest.mark.asyncio
async def test_rules_that_no_longer_match_the_schema_fail_the_run() -> None:
    w = await seed()
    async with AsyncSessionLocal() as db:  # the dataset lost its "price" field
        await db.execute(
            update(Dataset)
            .where(Dataset.id == w.dataset_id)
            .values(
                schema_definition={
                    "fields": {"sku": {"type": "string", "required": True}},
                    "key_fields": ["sku"],
                },
                schema_version=2,
            )
        )
        await db.commit()
    assert await run_with(w.run_ids[0], page([("A", "1")])) is RunDisposition.FAILED
    run = await run_row(w.run_ids[0])
    assert run.error_category == "VALIDATION_ERROR" and run.error_retryable is False
    assert await count(ExtractedRecord, ExtractedRecord.dataset_id == w.dataset_id) == 0


@pytest.mark.asyncio
async def test_dataset_changed_while_processing_is_retried_and_stores_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = await seed()
    real = scrape_module.prepare_extraction

    async def bump_schema_after_prepare(*args: Any, **kwargs: Any) -> Any:
        prepared = await real(*args, **kwargs)
        async with AsyncSessionLocal() as db:
            await db.execute(
                update(Dataset).where(Dataset.id == w.dataset_id).values(schema_version=2)
            )
            await db.commit()
        return prepared

    monkeypatch.setattr(scrape_module, "prepare_extraction", bump_schema_after_prepare)
    disposition = await run_with(w.run_ids[0], page([("A", "1")]))

    assert disposition is RunDisposition.RETRY_SCHEDULED
    run = await run_row(w.run_ids[0])
    assert (run.status, run.error_category, run.error_retryable) == (
        "FAILED",
        "VALIDATION_ERROR",
        True,
    )
    assert await count(ExtractedRecord, ExtractedRecord.dataset_id == w.dataset_id) == 0
    assert await summary_or_none(w.run_ids[0]) is None
    assert await count(ScrapeRun, ScrapeRun.job_id == w.job_id, ScrapeRun.status == "QUEUED") == 1


@pytest.mark.asyncio
async def test_a_storage_failure_rolls_back_everything_including_the_run_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = await seed()

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("secret-detail-must-not-leak")

    # records and failures are inserted first; the summary insert then fails
    monkeypatch.setattr("worker.db.extraction._insert_run_extraction", boom)
    disposition = await run_with(w.run_ids[0], page([("A", "1"), ("", "1")]))

    assert disposition is RunDisposition.FAILED
    run = await run_row(w.run_ids[0])
    assert (run.status, run.error_category, run.error_retryable) == (
        "FAILED",
        "INTERNAL_ERROR",
        False,
    )
    assert "secret-detail" not in (run.error_message or "")
    assert await count(ExtractedRecord, ExtractedRecord.dataset_id == w.dataset_id) == 0
    assert (
        await count(RecordValidationFailure, RecordValidationFailure.scrape_run_id == w.run_ids[0])
        == 0
    )
    assert await summary_or_none(w.run_ids[0]) is None
    assert await count(DeadLetter, DeadLetter.run_id == w.run_ids[0]) == 1


@pytest.mark.asyncio
async def test_a_redelivered_message_never_stores_twice() -> None:
    w = await seed()
    body = page([("A", "1")])
    first = await run_with(w.run_ids[0], body)
    second = await run_with(w.run_ids[0], body)
    assert (first, second) == (RunDisposition.SUCCEEDED, RunDisposition.SKIPPED)
    assert await count(ExtractedRecord, ExtractedRecord.dataset_id == w.dataset_id) == 1


# --- concurrency ------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_runs_on_one_dataset_never_duplicate_a_version() -> None:
    w = await seed(targets=2)  # one job, two runs, same dataset, same record key
    prices = {w.target_ids[0]: "1", w.target_ids[1]: "2"}

    def behaviour(ctx: ExecutionContext) -> ExecutionResult:
        return html_result(page([("A", prices[ctx.target_id])]))

    resolver = ScriptedResolver(ScriptedAdapter(behaviour))
    results = await asyncio.gather(
        *(execute_run(r, resolver=resolver, schedule=_no_schedule) for r in w.run_ids)
    )
    assert results == [RunDisposition.SUCCEEDED, RunDisposition.SUCCEEDED]

    rows = await records(w.dataset_id)
    assert sorted(r.version for r in rows) == [1, 2]
    s1, s2 = await summary(w.run_ids[0]), await summary(w.run_ids[1])
    assert sorted(
        [s1.records_created + s2.records_created, s1.records_updated + s2.records_updated]
    ) == [1, 1]


@pytest.mark.asyncio
async def test_many_concurrent_writers_keep_versions_contiguous() -> None:
    w = await seed(targets=6)
    price_by_target = {t: str(i + 1) for i, t in enumerate(w.target_ids)}
    resolver = ScriptedResolver(
        ScriptedAdapter(lambda c: html_result(page([("A", price_by_target[c.target_id])])))
    )
    await asyncio.gather(
        *(execute_run(r, resolver=resolver, schedule=_no_schedule) for r in w.run_ids)
    )
    rows = await records(w.dataset_id)
    assert [r.version for r in rows] == list(range(1, 7))
    assert len({r.content_hash for r in rows}) == 6


# --- survival and cascades --------------------------------------------------


@pytest.mark.asyncio
async def test_records_survive_target_deletion() -> None:
    w = await seed()
    await run_page(w, [("A", "1")], first=True)
    async with AsyncSessionLocal() as db:
        await db.execute(delete(Target).where(Target.id == w.target_ids[0]))
        await db.commit()
    (row,) = await records(w.dataset_id)
    assert row.target_id is None  # SET NULL, the record and its snapshot columns remain
    assert row.source_url == "https://example.test/final"
    assert row.scraper_version == 1


@pytest.mark.asyncio
async def test_deleting_a_dataset_removes_its_records_but_not_the_run() -> None:
    w = await seed()
    run = await run_page(w, [("A", "1"), ("", "1")], first=True)
    async with AsyncSessionLocal() as db:
        await db.execute(delete(Dataset).where(Dataset.id == w.dataset_id))
        await db.commit()
    assert await count(ExtractedRecord, ExtractedRecord.dataset_id == w.dataset_id) == 0
    assert await count(RunExtraction, RunExtraction.scrape_run_id == run) == 0
    assert await count(RecordValidationFailure, RecordValidationFailure.scrape_run_id == run) == 0
    assert (await run_row(run)).status == "SUCCEEDED"


# --- database-level integrity (the backstop under the application) ----------


def _record(w: World, **over: Any) -> ExtractedRecord:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organization_id": w.organization_id,
        "dataset_id": w.dataset_id,
        "record_key": '["K"]',
        "version": 1,
        "data": {"sku": "K"},
        "content_hash": "a" * 64,
        "schema_version": 1,
        "scraper_version": 1,
        "extracted_at": func.now(),
    }
    base.update(over)
    return ExtractedRecord(**base)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        {"content_hash": "short"},
        {"version": 0},
        {"data": []},
        {"schema_version": 0},
        {"source_content_hash": "short"},
    ],
    ids=["hash_len", "version_positive", "data_not_object", "schema_positive", "source_hash_len"],
)
async def test_database_rejects_malformed_record_rows(bad: dict[str, Any]) -> None:
    w = await seed(with_extraction=False)
    async with AsyncSessionLocal() as db:
        db.add(_record(w, **bad))
        with pytest.raises(IntegrityError):
            await db.commit()


@pytest.mark.asyncio
async def test_database_rejects_a_duplicate_key_and_version() -> None:
    w = await seed(with_extraction=False)
    async with AsyncSessionLocal() as db:
        db.add(_record(w))
        await db.commit()
    async with AsyncSessionLocal() as db:
        db.add(_record(w, content_hash="b" * 64))
        with pytest.raises(IntegrityError):
            await db.commit()


@pytest.mark.asyncio
async def test_database_allows_the_same_content_under_different_versions() -> None:
    w = await seed(with_extraction=False)
    async with AsyncSessionLocal() as db:
        db.add_all([_record(w, version=1), _record(w, version=2), _record(w, version=3)])
        await db.commit()
    assert len(await records(w.dataset_id)) == 3  # no unique on content_hash (A->B->A)


@pytest.mark.asyncio
async def test_database_rejects_unbalanced_run_extraction_counters() -> None:
    w = await seed(with_extraction=False)
    async with AsyncSessionLocal() as db:
        db.add(
            RunExtraction(
                scrape_run_id=w.run_ids[0],
                organization_id=w.organization_id,
                dataset_id=w.dataset_id,
                schema_version=1,
                records_found=5,
                records_invalid=1,
                records_duplicate=0,
                records_unchanged=0,
                records_created=1,
                records_updated=0,  # 1 + 1 != 5
                failures_truncated=False,
                source_content_hash="c" * 64,
                source_content_length=10,
            )
        )
        with pytest.raises(IntegrityError):
            await db.commit()
