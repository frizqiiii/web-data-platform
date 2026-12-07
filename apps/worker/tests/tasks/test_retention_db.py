"""Phase 8 stage 5 (ADR-018): retention sweeps against real PostgreSQL.

Object storage is the in-memory store, one unique bucket per test so rows other
tests left behind are never touched. Status as authored: UNVERIFIED until run.

    docker compose up -d postgres redis
    uv run alembic -c migrations/alembic.ini upgrade head
    uv run pytest apps/worker/tests/tasks/test_retention_db.py -v
"""

import asyncio
import hashlib

import pytest
from app.core.database import AsyncSessionLocal
from app.models.audit_log import AuditLog
from app.models.raw_document import RawDocument
from retention_helpers import (
    BODY,
    add_doc,
    add_versions,
    cleanup_retention_data,  # noqa: F401  (fixture)
    doc,
    new_store,
    seed_world,
    set_policy,
    versions,
)
from sqlalchemy import func, select
from worker.db.extraction import advisory_key
from worker.tasks import retention as retention_module
from worker.tasks.retention import sweep_raw, sweep_versions

from packages.storage import StorageUnavailable

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("cleanup_retention_data")]

BIG = 500  # batch size large enough that rows left by other tests cannot crowd ours out


async def _audits(action: str, resource_id: str | None = None) -> list[AuditLog]:
    async with AsyncSessionLocal() as db:
        stmt = select(AuditLog).where(AuditLog.action == action)
        if resource_id is not None:
            stmt = stmt.where(AuditLog.resource_id == resource_id)
        return list((await db.scalars(stmt)).all())


# --- raw documents -----------------------------------------------------------


@pytest.mark.asyncio
async def test_expired_document_is_deleted_and_tombstoned() -> None:
    world, store = await seed_world(), new_store()
    doc_id, key = await add_doc(world, store, retention_days=-1)
    before = len(await _audits("RAW_DOCUMENTS_EXPIRED"))

    result = await sweep_raw(store=store, batch_size=BIG)

    assert result.deleted >= 1 and result.storage_configured
    assert store.keys == []
    row = await doc(doc_id)
    assert row.status == "DELETED" and row.deleted_at is not None
    assert row.content_hash == hashlib.sha256(BODY).hexdigest()  # the tombstone keeps it
    assert len(await _audits("RAW_DOCUMENTS_EXPIRED")) == before + 1


@pytest.mark.asyncio
async def test_documents_that_are_not_due_are_left_alone() -> None:
    world, store = await seed_world(), new_store()
    fresh, _ = await add_doc(world, store, retention_days=10)
    no_limit, _ = await add_doc(world, store, retention_days=None)
    pending, _ = await add_doc(world, store, status="PENDING")
    gone, _ = await add_doc(world, store, status="DELETED", put=False)
    missing, _ = await add_doc(world, store, status="MISSING", put=False)

    await sweep_raw(store=store, batch_size=BIG)

    assert [(await doc(i)).status for i in (fresh, no_limit, pending, gone, missing)] == [
        "AVAILABLE",
        "AVAILABLE",
        "PENDING",
        "DELETED",
        "MISSING",
    ]
    assert len(store.keys) == 3  # fresh, no_limit, pending


@pytest.mark.asyncio
async def test_sweep_is_idempotent() -> None:
    world, store = await seed_world(), new_store()
    doc_id, _ = await add_doc(world, store)
    await sweep_raw(store=store, batch_size=BIG)
    await sweep_raw(store=store, batch_size=BIG)
    assert (await doc(doc_id)).status == "DELETED"
    assert store.calls.count("delete") == 1  # the second pass found nothing to do


@pytest.mark.asyncio
async def test_already_absent_object_still_completes_the_row() -> None:
    world, store = await seed_world(), new_store()
    doc_id, _ = await add_doc(world, store, put=False)
    await sweep_raw(store=store, batch_size=BIG)
    assert (await doc(doc_id)).status == "DELETED"


@pytest.mark.asyncio
async def test_storage_failure_leaves_the_row_resumable_then_next_pass_finishes() -> None:
    world, store = await seed_world(), new_store()
    doc_id, _ = await add_doc(world, store)
    store.fail_next("delete", StorageUnavailable("boom"))

    first = await sweep_raw(store=store, batch_size=BIG)
    row = await doc(doc_id)
    assert first.failed >= 1
    assert row.status == "DELETING" and row.deletion_attempts == 1
    assert len(store.keys) == 1  # the object is still there

    await sweep_raw(store=store, batch_size=BIG)
    row = await doc(doc_id)
    assert row.status == "DELETED" and store.keys == []


@pytest.mark.asyncio
async def test_a_failing_row_is_tried_once_per_pass_not_in_a_loop() -> None:
    world, store = await seed_world(), new_store()
    doc_id, _ = await add_doc(world, store)
    store.fail_next("delete", StorageUnavailable("boom"), times=10)
    await sweep_raw(store=store, batch_size=BIG)
    assert (await doc(doc_id)).deletion_attempts == 1


@pytest.mark.asyncio
async def test_rows_that_exhausted_their_attempts_stay_deleting_and_are_reported() -> None:
    world, store = await seed_world(), new_store()
    doc_id, _ = await add_doc(world, store, status="AVAILABLE")
    # Move it to DELETING with the attempts used up.
    async with AsyncSessionLocal() as db:
        found = (await db.scalars(select(RawDocument).where(RawDocument.id == doc_id))).one()
        found.status = "DELETING"
        found.deletion_attempts = 5
        await db.commit()

    result = await sweep_raw(store=store, batch_size=BIG, max_attempts=5)

    assert result.stuck >= 1
    row2 = await doc(doc_id)
    assert row2.status == "DELETING" and len(store.keys) == 1


@pytest.mark.asyncio
async def test_document_of_another_bucket_is_never_touched() -> None:
    world, store = await seed_world(), new_store()
    doc_id, _ = await add_doc(world, store, bucket="some-other-bucket")
    await sweep_raw(store=store, batch_size=BIG)
    assert (await doc(doc_id)).status == "AVAILABLE"
    assert "delete" not in store.calls


@pytest.mark.asyncio
async def test_unconfigured_storage_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    world, store = await seed_world(), new_store()
    doc_id, _ = await add_doc(world, store)
    monkeypatch.setattr(retention_module, "build_object_store", lambda: None)
    result = await sweep_raw(batch_size=BIG)
    assert result.storage_configured is False
    assert (await doc(doc_id)).status == "AVAILABLE"


@pytest.mark.asyncio
async def test_concurrent_sweeps_delete_each_object_exactly_once() -> None:
    world, store = await seed_world(), new_store()
    ids = [(await add_doc(world, store))[0] for _ in range(10)]

    await asyncio.gather(
        sweep_raw(store=store, batch_size=BIG),
        sweep_raw(store=store, batch_size=BIG),
        sweep_raw(store=store, batch_size=BIG),
    )

    assert [(await doc(i)).status for i in ids] == ["DELETED"] * 10
    assert store.calls.count("delete") == 10  # SKIP LOCKED: never twice
    assert store.keys == []


# --- record versions ---------------------------------------------------------


@pytest.mark.asyncio
async def test_without_a_policy_nothing_is_deleted() -> None:
    world = await seed_world()
    await add_versions(world, "k", [100, 90, 80, 70])
    await sweep_versions(batch_size=BIG)
    assert await versions(world, "k") == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_keep_last_removes_older_versions_and_keeps_the_latest() -> None:
    world = await seed_world()
    await add_versions(world, "a", [5, 4, 3, 2, 1])  # 5 versions
    await add_versions(world, "b", [1])  # one version: untouched
    await set_policy(world, keep_last=2)

    result = await sweep_versions(batch_size=BIG)

    assert result.deleted >= 3
    assert await versions(world, "a") == [4, 5]
    assert await versions(world, "b") == [1]


@pytest.mark.asyncio
async def test_max_age_removes_old_history_but_never_the_latest() -> None:
    world = await seed_world()
    await add_versions(world, "old", [200, 150, 100])  # all older than 30 days
    await add_versions(world, "mixed", [200, 100, 1])
    await set_policy(world, max_age_days=30)

    await sweep_versions(batch_size=BIG)

    assert await versions(world, "old") == [3]  # the latest survives even though it is old
    assert await versions(world, "mixed") == [3]


@pytest.mark.asyncio
async def test_with_both_rules_a_version_kept_by_either_rule_survives() -> None:
    world = await seed_world()
    await add_versions(world, "stale", [100, 100, 100, 1])  # v1,v2: outside last 2 AND old
    await add_versions(world, "fresh", [3, 2, 2, 1])  # v1,v2: outside last 2 but recent
    await set_policy(world, keep_last=2, max_age_days=30)

    await sweep_versions(batch_size=BIG)

    assert await versions(world, "stale") == [3, 4]
    assert await versions(world, "fresh") == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_deletion_is_bounded_per_pass_and_resumes_next_pass() -> None:
    world = await seed_world()
    await add_versions(world, "k", [50 - i for i in range(11)])  # 11 versions
    await set_policy(world, keep_last=1)

    first = await sweep_versions(batch_size=3, max_batches=2)
    assert len(await versions(world, "k")) == 11 - 6 and first.deleted >= 6
    await sweep_versions(batch_size=3, max_batches=10)
    assert await versions(world, "k") == [11]


@pytest.mark.asyncio
async def test_every_pruning_batch_is_audited_with_aggregates_only() -> None:
    world = await seed_world()
    await add_versions(world, "k", [9, 8, 7, 6])
    await set_policy(world, keep_last=1)
    await sweep_versions(batch_size=BIG)

    rows = await _audits("DATASET_VERSIONS_PRUNED", str(world.dataset_id))
    assert len(rows) == 1
    meta = rows[0].metadata_ or {}
    assert meta == {
        "rows_deleted": 3,
        "oldest_version_deleted": 1,
        "newest_version_deleted": 3,
        "keep_last": 1,
        "max_age_days": None,
    }
    assert rows[0].organization_id == world.organization_id


@pytest.mark.asyncio
async def test_a_second_pass_changes_nothing_and_writes_no_audit() -> None:
    world = await seed_world()
    await add_versions(world, "k", [9, 8, 7])
    await set_policy(world, keep_last=1)
    await sweep_versions(batch_size=BIG)
    await sweep_versions(batch_size=BIG)
    assert len(await _audits("DATASET_VERSIONS_PRUNED", str(world.dataset_id))) == 1


@pytest.mark.asyncio
async def test_the_sweep_waits_for_the_extraction_writers_advisory_lock() -> None:
    world = await seed_world()
    await add_versions(world, "k", [9, 8, 7])
    await set_policy(world, keep_last=1)

    async with AsyncSessionLocal() as holder:
        await holder.execute(select(func.pg_advisory_xact_lock(advisory_key(world.dataset_id))))
        task = asyncio.create_task(sweep_versions(batch_size=BIG))
        await asyncio.sleep(1.0)
        assert not task.done()  # blocked behind the writer's lock
        assert await versions(world, "k") == [1, 2, 3]
        await holder.rollback()  # releases the lock
    await asyncio.wait_for(task, timeout=30)
    assert await versions(world, "k") == [3]


@pytest.mark.asyncio
async def test_retention_leaves_other_datasets_alone() -> None:
    mine, other = await seed_world(), await seed_world()
    await add_versions(mine, "k", [9, 8, 7])
    await add_versions(other, "k", [9, 8, 7])
    await set_policy(mine, keep_last=1)
    await sweep_versions(batch_size=BIG)
    assert await versions(mine, "k") == [3]
    assert await versions(other, "k") == [1, 2, 3]
