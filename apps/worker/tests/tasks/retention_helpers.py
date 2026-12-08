"""Seeding and cleanup helpers for the retention / reconciliation tests (not a test module).

The cleanup fixture lives here, not in a conftest.py: a second conftest.py in a
directory without __init__.py makes `mypy apps/` fail with a duplicate module name.

raw_documents references organizations and runs with ON DELETE RESTRICT, so the
test organizations (slug 'ret-%') are removed in two steps; the rest cascades.
"""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest_asyncio
from app.core.database import AsyncSessionLocal
from app.models.dataset import Dataset
from app.models.extracted_record import ExtractedRecord
from app.models.job import Job
from app.models.organization import Organization
from app.models.project import Project
from app.models.raw_document import RawDocument
from app.models.scrape_run import ScrapeRun
from app.models.scraper import Scraper
from app.models.target import Target
from sqlalchemy import select, text, update

from packages.storage import InMemoryObjectStore, raw_document_key

SCHEMA = {"fields": {"sku": {"type": "string", "required": True}}, "key_fields": ["sku"]}
BODY = b"<html>raw</html>"


@dataclass(frozen=True)
class World:
    organization_id: uuid.UUID
    project_id: uuid.UUID
    scraper_id: uuid.UUID
    job_id: uuid.UUID
    dataset_id: uuid.UUID
    target_id: uuid.UUID


def new_store() -> InMemoryObjectStore:
    # A unique bucket per test: rows left by other tests are in other buckets.
    return InMemoryObjectStore(bucket=f"ret-{uuid.uuid4().hex[:12]}")


async def seed_world() -> World:
    suffix = uuid.uuid4().hex[:12]
    async with AsyncSessionLocal() as db:
        org = Organization(id=uuid.uuid4(), name="Ret Org", slug=f"ret-org-{suffix}")
        db.add(org)
        await db.flush()
        project = Project(
            id=uuid.uuid4(), organization_id=org.id, name="P", slug=f"ret-proj-{suffix}"
        )
        db.add(project)
        await db.flush()
        dataset = Dataset(
            id=uuid.uuid4(),
            organization_id=org.id,
            project_id=project.id,
            name="D",
            slug=f"ret-ds-{suffix}",
            schema_definition=SCHEMA,
            schema_version=1,
        )
        scraper = Scraper(
            id=uuid.uuid4(),
            project_id=project.id,
            name="S",
            slug=f"ret-scraper-{suffix}",
            engine="HTTP",
            configuration={"timeout_seconds": 30},
            credential_reference=None,
            status="ACTIVE",
            version=1,
        )
        db.add_all([dataset, scraper])
        await db.flush()
        target = Target(
            id=uuid.uuid4(), scraper_id=scraper.id, url=f"https://example.test/{suffix}"
        )
        db.add(target)
        await db.flush()
        job = Job(
            id=uuid.uuid4(),
            organization_id=org.id,
            project_id=project.id,
            scraper_id=scraper.id,
            scraper_version=1,
        )
        db.add(job)
        await db.commit()
        return World(org.id, project.id, scraper.id, job.id, dataset.id, target.id)


async def add_run(world: World, status: str = "SUCCEEDED") -> uuid.UUID:
    now = datetime.now(UTC)
    fields: dict[str, Any] = {}
    if status == "RUNNING":
        fields["started_at"] = now
    elif status == "SUCCEEDED":
        fields.update(started_at=now, finished_at=now)
    elif status == "FAILED":
        fields.update(
            started_at=now,
            finished_at=now,
            error_category="HTTP_ERROR",
            error_message="boom",
            error_retryable=False,
        )
    async with AsyncSessionLocal() as db:
        # One Job per run: (job, target, attempt) is unique, and every run here is attempt 1.
        job = Job(
            id=uuid.uuid4(),
            organization_id=world.organization_id,
            project_id=world.project_id,
            scraper_id=world.scraper_id,
            scraper_version=1,
        )
        db.add(job)
        await db.flush()
        run = ScrapeRun(
            id=uuid.uuid4(),
            job_id=job.id,
            organization_id=world.organization_id,
            target_id=world.target_id,
            target_url="https://example.test/",
            attempt_number=1,
            status=status,
            engine="HTTP",
            **fields,
        )
        db.add(run)
        await db.commit()
        return run.id


async def add_doc(
    world: World,
    store: InMemoryObjectStore,
    *,
    status: str = "AVAILABLE",
    retention_days: float | None = -1,  # negative = already expired
    created_hours_ago: float = 0,
    body: bytes = BODY,
    put: bool = True,
    bucket: str | None = None,
    run_status: str = "SUCCEEDED",
    deletion_attempts: int = 0,
    length_override: int | None = None,
) -> tuple[uuid.UUID, str]:
    """Returns (document_id, object_key)."""
    run_id = await add_run(world, run_status)
    key = raw_document_key(world.organization_id, run_id)
    if put:
        await store.put_object(key, body, content_type="text/html")
    now = datetime.now(UTC)
    async with AsyncSessionLocal() as db:
        doc = RawDocument(
            id=uuid.uuid4(),
            organization_id=world.organization_id,
            scrape_run_id=run_id,
            storage_provider="memory",
            bucket=bucket if bucket is not None else store.bucket,
            object_key=key,
            content_hash=hashlib.sha256(body).hexdigest(),
            content_length=length_override if length_override is not None else len(body),
            content_type="text/html",
            status=status,
            created_at=now - timedelta(hours=created_hours_ago),
            stored_at=now if status == "AVAILABLE" else None,
            retention_until=(
                now + timedelta(days=retention_days)
                if status == "AVAILABLE" and retention_days is not None
                else None
            ),
            deleted_at=now if status == "DELETED" else None,
            deletion_attempts=deletion_attempts,
        )
        db.add(doc)
        await db.commit()
        return doc.id, key


async def doc(doc_id: uuid.UUID) -> RawDocument:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(RawDocument).where(RawDocument.id == doc_id))).scalar_one()


async def set_scraper(
    world: World,
    *,
    configuration: dict[str, Any] | None = None,
    version: int | None = None,
    status: str | None = None,
) -> None:
    values: dict[str, Any] = {}
    if configuration is not None:
        values["configuration"] = configuration
    if version is not None:
        values["version"] = version
    if status is not None:
        values["status"] = status
    async with AsyncSessionLocal() as db:
        await db.execute(update(Scraper).where(Scraper.id == world.scraper_id).values(**values))
        await db.commit()


def extraction_config(world: World) -> dict[str, Any]:
    return {
        "timeout_seconds": 30,
        "extraction": {
            "dataset_id": str(world.dataset_id),
            "parser": "html",
            "record_selector": "li.i",
            "fields": {"sku": {"selector": "b"}},
        },
    }


async def set_policy(
    world: World, *, keep_last: int | None = None, max_age_days: int | None = None
) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(Dataset)
            .where(Dataset.id == world.dataset_id)
            .values(version_keep_last=keep_last, version_max_age_days=max_age_days)
        )
        await db.commit()


async def add_versions(world: World, record_key: str, ages_days: list[float]) -> None:
    """One row per version; ages_days[i] is the age of version i+1 (so the
    LAST entry is the latest version)."""
    now = datetime.now(UTC)
    async with AsyncSessionLocal() as db:
        for index, age in enumerate(ages_days, start=1):
            db.add(
                ExtractedRecord(
                    id=uuid.uuid4(),
                    organization_id=world.organization_id,
                    dataset_id=world.dataset_id,
                    record_key=record_key,
                    version=index,
                    data={"sku": record_key, "v": index},
                    content_hash=hashlib.sha256(f"{record_key}-{index}".encode()).hexdigest(),
                    schema_version=1,
                    scraper_version=1,
                    extracted_at=now - timedelta(days=age),
                )
            )
        await db.commit()


async def versions(world: World, record_key: str) -> list[int]:
    async with AsyncSessionLocal() as db:
        rows = await db.scalars(
            select(ExtractedRecord.version)
            .where(
                ExtractedRecord.dataset_id == world.dataset_id,
                ExtractedRecord.record_key == record_key,
            )
            .order_by(ExtractedRecord.version)
        )
        return list(rows.all())


_DELETE_RAW = text(
    "DELETE FROM raw_documents WHERE organization_id IN "
    "(SELECT id FROM organizations WHERE slug LIKE 'ret-%')"
)
_DELETE_ORGS = text("DELETE FROM organizations WHERE slug LIKE 'ret-%'")


async def _cleanup() -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(_DELETE_RAW)
        await db.execute(_DELETE_ORGS)
        await db.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def cleanup_retention_data():  # type: ignore[no-untyped-def]
    await _cleanup()  # also heals leftovers from an interrupted run
    yield
    await _cleanup()
