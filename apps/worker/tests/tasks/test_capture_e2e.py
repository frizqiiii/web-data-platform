"""Phase 8 stage 6: capture -> read -> retention -> reconcile -> replay -> delete,
against a REAL S3-compatible server (SeaweedFS) and real PostgreSQL.

Skipped unless STORAGE_TEST_ENDPOINT is set (CI sets it; locally
`docker compose up -d storage` and the variables from docs/operations).
The engine is scripted (SSRF protection blocks loopback; no live website), so
what is real here is the storage server, the S3 adapter, PostgreSQL and every
write path. The API side is exercised through its services; HTTP/role behaviour
is covered by test_raw_document_endpoints.py. Each test uses its own bucket.

Executed 2026-12-08 on the maintainer's machine against SeaweedFS and real PostgreSQL (with the
storage suites: 68 passed). Not executed against AWS S3: that stays UNVERIFIED.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.core.database import AsyncSessionLocal
from app.models.extracted_record import ExtractedRecord
from app.models.job import Job
from app.models.raw_document import RawDocument
from app.services import raw_document_service as api_svc
from sqlalchemy import func, select, update
from test_raw_capture_db import PAGE, ok_result, raw_doc, run, seed
from worker.tasks import scrape as scrape_module
from worker.tasks.replay import ReplayOutcome, replay
from worker.tasks.retention import reconcile, sweep_raw

from packages.storage import S3ObjectStore, StorageNotFound, raw_document_key

_ENDPOINT = os.environ.get("STORAGE_TEST_ENDPOINT")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _ENDPOINT, reason="STORAGE_TEST_ENDPOINT is not set"),
]


@pytest.fixture
def real_store(monkeypatch: pytest.MonkeyPatch) -> S3ObjectStore:
    import time

    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError

    assert _ENDPOINT
    access = os.environ.get("STORAGE_TEST_ACCESS_KEY", "platform")
    secret = os.environ.get("STORAGE_TEST_SECRET_KEY", "platform123")
    bucket = f"wdp-e2e-{uuid.uuid4().hex[:12]}"
    admin = boto3.client(
        "s3",
        endpoint_url=_ENDPOINT,
        aws_access_key_id=access,
        aws_secret_access_key=secret,
        region_name="us-east-1",
        config=Config(retries={"max_attempts": 1}, connect_timeout=3, read_timeout=10),
    )
    deadline = time.monotonic() + 90
    while True:  # a fresh container accepts connections before it serves S3
        try:
            admin.create_bucket(Bucket=bucket)
            break
        except ClientError:
            break
        except BotoCoreError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1)
    store = S3ObjectStore.from_settings(
        bucket=bucket,
        region="us-east-1",
        access_key_id=access,
        secret_access_key=secret,
        endpoint_url=_ENDPOINT,
        force_path_style=True,
        provider="seaweedfs",
    )
    monkeypatch.setattr(scrape_module, "build_object_store", lambda: store)
    return store


async def _scraper_id(job_id: uuid.UUID) -> uuid.UUID:
    async with AsyncSessionLocal() as db:
        found = await db.scalar(select(Job.scraper_id).where(Job.id == job_id))
        assert found is not None
        return found


async def _capture(real_store: S3ObjectStore) -> tuple[Any, RawDocument]:
    world = await seed({"retain": "always"})
    await run(world.run_id, ok_result(PAGE))
    doc = await raw_doc(world.run_id)
    assert doc is not None and doc.status == "AVAILABLE"
    return world, doc


@pytest.mark.asyncio
async def test_capture_stores_a_verified_object_on_the_real_server(
    real_store: S3ObjectStore,
) -> None:
    world, doc = await _capture(real_store)
    key = raw_document_key(world.organization_id, world.run_id)
    assert (doc.bucket, doc.object_key, doc.storage_provider) == (
        real_store.bucket,
        key,
        "seaweedfs",
    )
    info = await real_store.head_object(key)
    assert info.content_length == len(PAGE) == doc.content_length
    assert info.sha256_hex == doc.content_hash
    stored = await real_store.get_object(
        key, max_bytes=doc.content_length, expected_sha256_hex=doc.content_hash
    )
    assert stored.body == PAGE


@pytest.mark.asyncio
async def test_api_read_verifies_bytes_and_detects_tampering_and_loss(
    real_store: S3ObjectStore,
) -> None:
    world, doc = await _capture(real_store)
    key = raw_document_key(world.organization_id, world.run_id)

    async with AsyncSessionLocal() as db:
        row = (await db.scalars(select(RawDocument).where(RawDocument.id == doc.id))).one()
        assert await api_svc.read_bytes(db, row, real_store) == PAGE

        await real_store.put_object(key, b"tampered on the server")
        with pytest.raises(api_svc.IntegrityFailure):
            await api_svc.read_bytes(db, row, real_store)

        await real_store.delete_object(key)
        with pytest.raises(api_svc.DocumentGone):
            await api_svc.read_bytes(db, row, real_store)
        assert row.status == "MISSING"  # detected, recorded (committed by the endpoint)


@pytest.mark.asyncio
async def test_api_delete_removes_the_real_object_and_leaves_a_tombstone(
    real_store: S3ObjectStore,
) -> None:
    world, doc = await _capture(real_store)
    key = raw_document_key(world.organization_id, world.run_id)
    async with AsyncSessionLocal() as db:
        assert await api_svc.begin_delete(db, doc.id, real_store) is True
        assert await api_svc.finish_delete(db, doc.id, real_store) is True
        await db.commit()
    with pytest.raises(StorageNotFound):
        await real_store.head_object(key)
    after = await raw_doc(world.run_id)
    assert after is not None and after.status == "DELETED" and after.deleted_at is not None
    async with AsyncSessionLocal() as db:  # second call: nothing to do
        assert await api_svc.begin_delete(db, doc.id, real_store) is False


@pytest.mark.asyncio
async def test_retention_sweep_deletes_an_expired_document_from_the_real_server(
    real_store: S3ObjectStore,
) -> None:
    world, doc = await _capture(real_store)
    key = raw_document_key(world.organization_id, world.run_id)
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(RawDocument)
            .where(RawDocument.id == doc.id)
            .values(retention_until=datetime.now(UTC) - timedelta(minutes=1))
        )
        await db.commit()

    result = await sweep_raw(store=real_store, batch_size=500)

    assert result.deleted >= 1
    with pytest.raises(StorageNotFound):
        await real_store.head_object(key)
    after = await raw_doc(world.run_id)
    assert after is not None and after.status == "DELETED"


@pytest.mark.asyncio
async def test_reconcile_scan_reports_an_orphan_on_the_real_server_and_keeps_it(
    real_store: S3ObjectStore,
) -> None:
    world, _ = await _capture(real_store)  # one known object
    orphan = raw_document_key(world.organization_id, uuid.uuid4())
    await real_store.put_object(orphan, b"no row points at me")

    result = await reconcile(store=real_store, scan=True)

    assert result.scanned == 2 and result.orphans == 1 and not result.scan_truncated
    assert (await real_store.head_object(orphan)).content_length == len(b"no row points at me")


@pytest.mark.asyncio
async def test_replay_reads_the_real_object_and_stores_records(
    real_store: S3ObjectStore,
) -> None:
    world, doc = await _capture(real_store)  # the scraper had no extraction rules then
    scraper_id = await _scraper_id(world.job_id)
    from app.models.scraper import Scraper

    async with AsyncSessionLocal() as db:
        await db.execute(
            update(Scraper)
            .where(Scraper.id == scraper_id)
            .values(
                version=2,
                configuration={
                    "timeout_seconds": 30,
                    "storage": {"retain": "always"},
                    "extraction": {
                        "dataset_id": str(world.dataset_id),
                        "parser": "html",
                        "record_selector": "li.i",
                        "fields": {"sku": {"selector": "b"}, "price": {"selector": "i"}},
                    },
                },
            )
        )
        await db.commit()

    result = await replay(doc.id, store=real_store)

    assert result.outcome is ReplayOutcome.STORED and result.created == 1
    async with AsyncSessionLocal() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(ExtractedRecord)
            .where(ExtractedRecord.dataset_id == world.dataset_id)
        )
    assert count == 1
    assert (await replay(doc.id, store=real_store)).outcome is ReplayOutcome.ALREADY_EXTRACTED
