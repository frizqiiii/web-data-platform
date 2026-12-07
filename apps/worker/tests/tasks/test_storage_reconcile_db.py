"""Phase 8 stage 5 (ADR-018): storage reconciliation against real PostgreSQL.

In-memory object store, one unique bucket per test. Status as authored:
UNVERIFIED until run.

    uv run pytest apps/worker/tests/tasks/test_storage_reconcile_db.py -v
"""

import hashlib

import pytest
from retention_helpers import (
    BODY,
    add_doc,
    cleanup_retention_data,  # noqa: F401  (fixture)
    doc,
    new_store,
    seed_world,
)
from worker.core.config import get_worker_settings
from worker.db.engine import worker_engine
from worker.tasks import retention as retention_module
from worker.tasks.retention import reconcile

from packages.storage import StorageUnavailable

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("cleanup_retention_data")]

STALE_HOURS = 3  # older than raw_pending_grace_seconds (1 h by default)


@pytest.mark.asyncio
async def test_stale_pending_with_a_matching_object_is_promoted() -> None:
    world, store = await seed_world(), new_store()
    # The run was recorded, the document never got finalized.
    doc_id, _ = await add_doc(
        world, store, status="PENDING", created_hours_ago=STALE_HOURS, run_status="FAILED"
    )

    result = await reconcile(store=store)

    row = await doc(doc_id)
    assert result.promoted >= 1
    assert row.status == "AVAILABLE" and row.stored_at is not None
    assert row.retention_until is not None and row.retention_until > row.stored_at
    assert len(store.keys) == 1  # the object is kept


@pytest.mark.asyncio
async def test_stale_pending_without_an_object_becomes_a_tombstone() -> None:
    world, store = await seed_world(), new_store()
    doc_id, _ = await add_doc(
        world, store, status="PENDING", created_hours_ago=STALE_HOURS, put=False
    )
    result = await reconcile(store=store)
    row = await doc(doc_id)
    assert result.tombstoned >= 1
    assert row.status == "DELETED" and row.deleted_at is not None
    assert row.content_hash == hashlib.sha256(BODY).hexdigest()


@pytest.mark.asyncio
async def test_stale_pending_with_a_mismatching_object_is_deleted() -> None:
    world, store = await seed_world(), new_store()
    doc_id, _ = await add_doc(
        world, store, status="PENDING", created_hours_ago=STALE_HOURS, length_override=9999
    )
    await reconcile(store=store)
    assert (await doc(doc_id)).status == "DELETED"
    assert store.keys == []


@pytest.mark.asyncio
async def test_pending_of_a_run_that_may_still_be_working_is_left_alone() -> None:
    world, store = await seed_world(), new_store()
    running, _ = await add_doc(
        world, store, status="PENDING", created_hours_ago=STALE_HOURS, run_status="RUNNING"
    )
    queued, _ = await add_doc(
        world, store, status="PENDING", created_hours_ago=STALE_HOURS, run_status="QUEUED"
    )
    result = await reconcile(store=store)
    assert (await doc(running)).status == "PENDING"
    assert (await doc(queued)).status == "PENDING"
    assert result.skipped >= 2 and len(store.keys) == 2


@pytest.mark.asyncio
async def test_recent_pending_is_not_touched() -> None:
    world, store = await seed_world(), new_store()
    doc_id, _ = await add_doc(world, store, status="PENDING", created_hours_ago=0.01)
    await reconcile(store=store)
    assert (await doc(doc_id)).status == "PENDING"
    assert "head" not in store.calls


@pytest.mark.asyncio
async def test_storage_error_leaves_the_row_pending_for_the_next_pass() -> None:
    world, store = await seed_world(), new_store()
    doc_id, _ = await add_doc(world, store, status="PENDING", created_hours_ago=STALE_HOURS)
    store.fail_next("head", StorageUnavailable("down"))
    first = await reconcile(store=store)
    assert first.failed >= 1 and (await doc(doc_id)).status == "PENDING"
    await reconcile(store=store)
    assert (await doc(doc_id)).status == "AVAILABLE"


@pytest.mark.asyncio
async def test_pending_of_another_bucket_is_never_touched() -> None:
    world, store = await seed_world(), new_store()
    doc_id, _ = await add_doc(
        world, store, status="PENDING", created_hours_ago=STALE_HOURS, bucket="other-bucket"
    )
    await reconcile(store=store)
    assert (await doc(doc_id)).status == "PENDING"
    assert "head" not in store.calls


@pytest.mark.asyncio
async def test_available_and_deleting_rows_are_not_reconcile_business() -> None:
    world, store = await seed_world(), new_store()
    available, _ = await add_doc(world, store, retention_days=-1)  # expired: the sweep's job
    deleting, _ = await add_doc(world, store, status="DELETING")
    await reconcile(store=store)
    assert (await doc(available)).status == "AVAILABLE"
    assert (await doc(deleting)).status == "DELETING"
    assert "delete" not in store.calls


@pytest.mark.asyncio
async def test_unconfigured_storage_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    world, store = await seed_world(), new_store()
    doc_id, _ = await add_doc(world, store, status="PENDING", created_hours_ago=STALE_HOURS)
    monkeypatch.setattr(retention_module, "build_object_store", lambda: None)
    result = await reconcile()
    assert result.storage_configured is False
    assert (await doc(doc_id)).status == "PENDING"


# --- orphan scan -------------------------------------------------------------


@pytest.mark.asyncio
async def test_scan_reports_unknown_objects_and_never_deletes_them() -> None:
    world, store = await seed_world(), new_store()
    await add_doc(world, store, retention_days=30)  # known: AVAILABLE row + object
    await add_doc(world, store, status="DELETED", put=True)  # row says deleted, object remains
    await store.put_object(f"orgs/{world.organization_id}/raw/{world.job_id}", b"no row at all")

    result = await reconcile(store=store, scan=True)

    assert result.scanned == 3 and result.orphans == 2
    assert result.scan_truncated is False
    assert len(store.keys) == 3  # report only


@pytest.mark.asyncio
async def test_scan_without_the_flag_does_not_list_the_bucket() -> None:
    world, store = await seed_world(), new_store()
    await add_doc(world, store)
    await reconcile(store=store)
    assert "list" not in store.calls


@pytest.mark.asyncio
async def test_scan_is_bounded_by_max_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    world, store = await seed_world(), new_store()
    for _ in range(5):
        await add_doc(world, store, retention_days=30)
    monkeypatch.setattr(retention_module, "SCAN_PAGE_SIZE", 2)

    async with worker_engine() as engine:
        scanned, orphans, truncated = await retention_module._scan_for_orphans(
            engine, store, max_keys=4
        )

    assert scanned == 4 and orphans == 0 and truncated is True


def test_pending_grace_exceeds_the_stale_running_threshold() -> None:
    settings = get_worker_settings()
    assert settings.raw_pending_grace_seconds > settings.stale_running_seconds
