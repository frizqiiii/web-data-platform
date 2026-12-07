"""Phase 8 stage 4: raw-document endpoints + dataset retention fields (ADR-018).

Real PostgreSQL + Redis; the object store is an in-memory fake injected with
`app.dependency_overrides[get_object_store]`. Rows are seeded through the ORM
(the worker writes them in production), so no network.

Status as authored: UNVERIFIED in the authoring sandbox (no Postgres/Redis).
"""

import hashlib
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from app.core.database import AsyncSessionLocal
from app.core.security import hash_password
from app.core.storage import get_object_store
from app.main import app
from app.models.audit_log import AuditLog
from app.models.job import Job
from app.models.organization_member import OrganizationMember, OrgRole
from app.models.raw_document import RawDocument, RawDocumentStatus
from app.models.scrape_run import ScrapeRun
from app.models.user import User
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

from packages.storage import (
    InMemoryObjectStore,
    StorageUnavailable,
    raw_document_key,
)

pytestmark = pytest.mark.integration

STRONG_PASSWORD = "correct horse battery staple 42!"
BUCKET = "test-bucket"
BODY = b"<html>raw body \x00\xff</html>"


def _slug(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@wdp-test-mail.com"


def _csrf(client: AsyncClient) -> dict[str, str]:
    token = client.cookies.get("csrf_token")
    assert token
    return {"X-CSRF-Token": token}


async def _register_login(client: AsyncClient) -> str:
    email = _email()
    r = await client.post(
        "/api/v1/auth/register", json={"email": email, "password": STRONG_PASSWORD, "name": "U"}
    )
    assert r.status_code == 201, r.text
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": STRONG_PASSWORD})
    assert r.status_code == 200, r.text
    return email


@pytest.fixture
def store() -> Any:
    fake = InMemoryObjectStore(bucket=BUCKET)
    app.dependency_overrides[get_object_store] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_object_store, None)


class World:
    def __init__(self, client: AsyncClient, org_id: str, project_id: str, email: str) -> None:
        self.client = client
        self.org_id = org_id
        self.project_id = project_id
        self.email = email

    async def new_run(self) -> str:
        r = await self.client.post(
            f"/api/v1/projects/{self.project_id}/scrapers",
            json={"name": "S", "slug": _slug("s"), "engine": "HTTP"},
            headers=_csrf(self.client),
        )
        assert r.status_code == 201, r.text
        async with AsyncSessionLocal() as db:
            job = Job(
                id=uuid.uuid4(),
                organization_id=uuid.UUID(self.org_id),
                project_id=uuid.UUID(self.project_id),
                scraper_id=uuid.UUID(r.json()["id"]),
                scraper_version=1,
            )
            db.add(job)
            await db.flush()
            run = ScrapeRun(
                id=uuid.uuid4(),
                job_id=job.id,
                organization_id=uuid.UUID(self.org_id),
                target_url="https://example.com/",
                attempt_number=1,
                status="QUEUED",
                engine="HTTP",
            )
            db.add(run)
            await db.commit()
            return str(run.id)

    async def seed_doc(
        self,
        store: InMemoryObjectStore | None,
        *,
        status: RawDocumentStatus = RawDocumentStatus.AVAILABLE,
        body: bytes = BODY,
        bucket: str = BUCKET,
        put: bool = True,
    ) -> tuple[str, str]:
        """Returns (run_id, document_id)."""
        run_id = await self.new_run()
        key = raw_document_key(uuid.UUID(self.org_id), uuid.UUID(run_id))
        if store is not None and put:
            await store.put_object(key, body, content_type="text/html")
        now = datetime.now(UTC)
        async with AsyncSessionLocal() as db:
            doc = RawDocument(
                id=uuid.uuid4(),
                organization_id=uuid.UUID(self.org_id),
                scrape_run_id=uuid.UUID(run_id),
                storage_provider="memory",
                bucket=bucket,
                object_key=key,
                content_hash=hashlib.sha256(body).hexdigest(),
                content_length=len(body),
                content_type="text/html",
                status=status.value,
                stored_at=now if status == RawDocumentStatus.AVAILABLE else None,
                retention_until=now + timedelta(days=30),
                deleted_at=now if status == RawDocumentStatus.DELETED else None,
            )
            db.add(doc)
            await db.commit()
            return run_id, str(doc.id)

    def download(self, doc_id: str, client: AsyncClient | None = None) -> Any:
        return (client or self.client).get(f"/api/v1/raw-documents/{doc_id}/download")

    def delete(self, doc_id: str, client: AsyncClient | None = None) -> Any:
        c = client or self.client
        return c.delete(f"/api/v1/raw-documents/{doc_id}", headers=_csrf(c))


@pytest_asyncio.fixture(loop_scope="session")
async def world() -> AsyncIterator[World]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        email = await _register_login(client)
        h = _csrf(client)
        r = await client.post(
            "/api/v1/organizations", json={"name": "Org", "slug": _slug("org")}, headers=h
        )
        org_id = r.json()["id"]
        r = await client.post(
            f"/api/v1/projects?organization_id={org_id}",
            json={"name": "P", "slug": _slug("p")},
            headers=h,
        )
        project_id = r.json()["id"]
        r = await client.patch(
            f"/api/v1/projects/{project_id}", json={"status": "ACTIVE"}, headers=h
        )
        assert r.status_code == 200, r.text
        yield World(client, org_id, project_id, email)


async def _member_client(org_id: str, role: OrgRole) -> AsyncClient:
    email = _email()
    async with AsyncSessionLocal() as db:
        user = User(
            id=uuid.uuid4(), email=email, password_hash=hash_password(STRONG_PASSWORD), name="M"
        )
        db.add(user)
        await db.flush()
        db.add(
            OrganizationMember(organization_id=uuid.UUID(org_id), user_id=user.id, role=role.value)
        )
        await db.commit()
    client = AsyncClient(transport=ASGITransport(app=app), base_url="https://test")
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": STRONG_PASSWORD})
    assert r.status_code == 200, r.text
    return client


async def _outsider() -> AsyncClient:
    client = AsyncClient(transport=ASGITransport(app=app), base_url="https://test")
    await _register_login(client)
    return client


async def _row(doc_id: str) -> RawDocument:
    async with AsyncSessionLocal() as db:
        doc = await db.scalar(select(RawDocument).where(RawDocument.id == uuid.UUID(doc_id)))
        assert doc is not None
        return doc


async def _audit_rows(action: str, doc_id: str) -> list[AuditLog]:
    async with AsyncSessionLocal() as db:
        rows = await db.scalars(
            select(AuditLog).where(AuditLog.action == action, AuditLog.resource_id == doc_id)
        )
        return list(rows.all())


# --- metadata ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_metadata_visible_to_viewer_without_internals(
    world: World, store: InMemoryObjectStore
) -> None:
    run_id, doc_id = await world.seed_doc(store)
    viewer = await _member_client(world.org_id, OrgRole.VIEWER)
    try:
        r = await viewer.get(f"/api/v1/runs/{run_id}/raw-document")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["id"] == doc_id and body["status"] == "AVAILABLE"
        assert body["content_length"] == len(BODY)
        assert body["content_hash"] == hashlib.sha256(BODY).hexdigest()
        assert not {"bucket", "object_key", "key", "url"} & set(body)
        assert "orgs/" not in r.text and BUCKET not in r.text
    finally:
        await viewer.aclose()


@pytest.mark.asyncio
async def test_run_metadata_404_cases(world: World, store: InMemoryObjectStore) -> None:
    run_id, _ = await world.seed_doc(store)
    empty_run = await world.new_run()
    r = await world.client.get(f"/api/v1/runs/{empty_run}/raw-document")
    assert r.status_code == 404
    r = await world.client.get(f"/api/v1/runs/{uuid.uuid4()}/raw-document")
    assert r.status_code == 404
    outsider = await _outsider()
    try:
        r = await outsider.get(f"/api/v1/runs/{run_id}/raw-document")
        assert r.status_code == 404
    finally:
        await outsider.aclose()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as anon:
        assert (await anon.get(f"/api/v1/runs/{run_id}/raw-document")).status_code == 401


# --- download ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_download_returns_exact_bytes_as_safe_attachment_and_audits(
    world: World, store: InMemoryObjectStore
) -> None:
    run_id, doc_id = await world.seed_doc(store)
    r = await world.download(doc_id)
    assert r.status_code == 200, r.text
    assert r.content == BODY
    assert r.headers["content-type"] == "application/octet-stream"
    assert r.headers["content-disposition"] == f'attachment; filename="raw-{run_id}.bin"'
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "sandbox" in r.headers["content-security-policy"]
    assert "no-store" in r.headers["cache-control"]
    rows = await _audit_rows("RAW_DOCUMENT_DOWNLOADED", doc_id)
    assert len(rows) == 1
    assert rows[0].metadata_ == {"scrape_run_id": run_id, "content_length": len(BODY)}


@pytest.mark.asyncio
async def test_download_role_matrix(world: World, store: InMemoryObjectStore) -> None:
    _, doc_id = await world.seed_doc(store)
    for role, expected in (
        (OrgRole.VIEWER, 403),
        (OrgRole.ANALYST, 200),
        (OrgRole.MANAGER, 200),
    ):
        client = await _member_client(world.org_id, role)
        try:
            r = await world.download(doc_id, client)
            assert r.status_code == expected, (role, r.text)
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_download_cross_tenant_unknown_and_anonymous(
    world: World, store: InMemoryObjectStore
) -> None:
    _, doc_id = await world.seed_doc(store)
    outsider = await _outsider()
    try:
        assert (await world.download(doc_id, outsider)).status_code == 404
        assert (await world.download(str(uuid.uuid4()), outsider)).status_code == 404
    finally:
        await outsider.aclose()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as anon:
        assert (await world.download(doc_id, anon)).status_code == 401
    assert "get" not in store.calls


@pytest.mark.asyncio
async def test_download_suspended_user_denied(world: World, store: InMemoryObjectStore) -> None:
    _, doc_id = await world.seed_doc(store)
    async with AsyncSessionLocal() as db:
        await db.execute(update(User).values(is_active=False).where(User.email == world.email))
        await db.commit()
    assert (await world.download(doc_id)).status_code == 401


@pytest.mark.asyncio
async def test_download_hash_mismatch_is_502_audited_and_leaks_nothing(
    world: World, store: InMemoryObjectStore
) -> None:
    run_id, doc_id = await world.seed_doc(store)
    store.corrupt(raw_document_key(uuid.UUID(world.org_id), uuid.UUID(run_id)), b"tampered")
    r = await world.download(doc_id)
    assert r.status_code == 502
    assert r.json() == {"detail": "Stored document failed integrity verification"}
    assert b"tampered" not in r.content
    assert len(await _audit_rows("RAW_DOCUMENT_INTEGRITY_FAILED", doc_id)) == 1
    assert (await _row(doc_id)).status == "AVAILABLE"


@pytest.mark.asyncio
async def test_download_missing_object_is_410_and_row_becomes_missing(
    world: World, store: InMemoryObjectStore
) -> None:
    _, doc_id = await world.seed_doc(store, put=False)
    r = await world.download(doc_id)
    assert r.status_code == 410
    assert (await _row(doc_id)).status == "MISSING"
    store.calls.clear()
    assert (await world.download(doc_id)).status_code == 410
    assert "get" not in store.calls  # no second storage round trip


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (RawDocumentStatus.PENDING, 409),
        (RawDocumentStatus.DELETING, 410),
        (RawDocumentStatus.DELETED, 410),
        (RawDocumentStatus.MISSING, 410),
    ],
)
async def test_download_non_available_states(
    world: World, store: InMemoryObjectStore, status: RawDocumentStatus, expected: int
) -> None:
    _, doc_id = await world.seed_doc(store, status=status)
    assert (await world.download(doc_id)).status_code == expected


@pytest.mark.asyncio
async def test_download_storage_outage_is_503_with_fixed_message(
    world: World, store: InMemoryObjectStore
) -> None:
    _, doc_id = await world.seed_doc(store)
    store.fail_next("get", StorageUnavailable("https://secret-endpoint.internal timed out"))
    r = await world.download(doc_id)
    assert r.status_code == 503
    assert r.json() == {"detail": "Object storage is unavailable"}
    assert "secret-endpoint" not in r.text


@pytest.mark.asyncio
async def test_download_without_configured_storage_is_503(world: World) -> None:
    _, doc_id = await world.seed_doc(None)
    app.dependency_overrides[get_object_store] = lambda: None
    try:
        assert (await world.download(doc_id)).status_code == 503
    finally:
        app.dependency_overrides.pop(get_object_store, None)


@pytest.mark.asyncio
async def test_download_refuses_document_from_another_bucket(
    world: World, store: InMemoryObjectStore
) -> None:
    _, doc_id = await world.seed_doc(store, bucket="some-other-bucket")
    r = await world.download(doc_id)
    assert r.status_code == 503
    assert "some-other-bucket" not in r.text


# --- delete ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_removes_object_writes_tombstone_and_audits(
    world: World, store: InMemoryObjectStore
) -> None:
    run_id, doc_id = await world.seed_doc(store)
    r = await world.delete(doc_id)
    assert r.status_code == 204, r.text
    assert store.keys == []
    row = await _row(doc_id)
    assert row.status == "DELETED" and row.deleted_at is not None
    assert row.content_hash == hashlib.sha256(BODY).hexdigest()  # tombstone keeps the hash
    assert len(await _audit_rows("RAW_DOCUMENT_DELETED", doc_id)) == 1
    assert (await world.download(doc_id)).status_code == 410
    meta = await world.client.get(f"/api/v1/runs/{run_id}/raw-document")
    assert meta.json()["status"] == "DELETED"


@pytest.mark.asyncio
async def test_delete_is_idempotent_and_audits_once(
    world: World, store: InMemoryObjectStore
) -> None:
    _, doc_id = await world.seed_doc(store)
    assert (await world.delete(doc_id)).status_code == 204
    assert (await world.delete(doc_id)).status_code == 204
    assert len(await _audit_rows("RAW_DOCUMENT_DELETED", doc_id)) == 1


@pytest.mark.asyncio
async def test_delete_role_matrix_csrf_and_isolation(
    world: World, store: InMemoryObjectStore
) -> None:
    _, doc_id = await world.seed_doc(store)
    for role in (OrgRole.VIEWER, OrgRole.ANALYST, OrgRole.OPERATOR):
        client = await _member_client(world.org_id, role)
        try:
            assert (await world.delete(doc_id, client)).status_code == 403, role
        finally:
            await client.aclose()
    r = await world.client.delete(f"/api/v1/raw-documents/{doc_id}")  # no CSRF header
    assert r.status_code == 403
    outsider = await _outsider()
    try:
        assert (await world.delete(doc_id, outsider)).status_code == 404
    finally:
        await outsider.aclose()
    assert store.keys != [] and (await _row(doc_id)).status == "AVAILABLE"
    manager = await _member_client(world.org_id, OrgRole.MANAGER)
    try:
        assert (await world.delete(doc_id, manager)).status_code == 204
    finally:
        await manager.aclose()


@pytest.mark.asyncio
async def test_delete_storage_failure_leaves_deleting_and_retry_completes(
    world: World, store: InMemoryObjectStore
) -> None:
    _, doc_id = await world.seed_doc(store)
    store.fail_next("delete", StorageUnavailable("boom"))
    r = await world.delete(doc_id)
    assert r.status_code == 503
    row = await _row(doc_id)
    assert row.status == "DELETING" and row.deletion_attempts == 1
    assert await _audit_rows("RAW_DOCUMENT_DELETED", doc_id) == []
    assert (await world.download(doc_id)).status_code == 410  # never served while deleting
    assert (await world.delete(doc_id)).status_code == 204
    row = await _row(doc_id)
    assert row.status == "DELETED" and store.keys == []


@pytest.mark.asyncio
async def test_delete_pending_is_409_and_missing_becomes_tombstone(
    world: World, store: InMemoryObjectStore
) -> None:
    _, pending = await world.seed_doc(store, status=RawDocumentStatus.PENDING)
    assert (await world.delete(pending)).status_code == 409
    assert (await _row(pending)).status == "PENDING"
    _, missing = await world.seed_doc(store, status=RawDocumentStatus.MISSING, put=False)
    assert (await world.delete(missing)).status_code == 204
    assert (await _row(missing)).status == "DELETED"


@pytest.mark.asyncio
async def test_delete_without_configured_storage_changes_nothing(world: World) -> None:
    _, doc_id = await world.seed_doc(None)
    app.dependency_overrides[get_object_store] = lambda: None
    try:
        assert (await world.delete(doc_id)).status_code == 503
    finally:
        app.dependency_overrides.pop(get_object_store, None)
    assert (await _row(doc_id)).status == "AVAILABLE"


# --- dataset version-retention fields ----------------------------------------

SCHEMA: dict[str, Any] = {
    "fields": {"sku": {"type": "string", "required": True}},
    "key_fields": ["sku"],
}


async def _dataset(world: World) -> str:
    r = await world.client.post(
        f"/api/v1/projects/{world.project_id}/datasets",
        json={"name": "D", "slug": _slug("d"), "schema_definition": SCHEMA},
        headers=_csrf(world.client),
    )
    assert r.status_code == 201, r.text
    assert r.json()["version_keep_last"] is None and r.json()["version_max_age_days"] is None
    return str(r.json()["id"])


async def _dataset_audits(dataset_id: str) -> list[AuditLog]:
    async with AsyncSessionLocal() as db:
        rows = await db.scalars(
            select(AuditLog).where(
                AuditLog.action == "DATASET_UPDATED", AuditLog.resource_id == dataset_id
            )
        )
        return list(rows.all())


def _patch(world: World, dataset_id: str, **body: Any) -> Any:
    return world.client.patch(
        f"/api/v1/datasets/{dataset_id}", json=body, headers=_csrf(world.client)
    )


@pytest.mark.asyncio
async def test_dataset_retention_set_clear_and_untouched(world: World) -> None:
    ds = await _dataset(world)
    r = await _patch(world, ds, version_keep_last=5, version_max_age_days=90)
    assert r.status_code == 200, r.text
    assert (r.json()["version_keep_last"], r.json()["version_max_age_days"]) == (5, 90)
    r = await _patch(world, ds, name="Renamed")  # omitted = unchanged
    assert (r.json()["version_keep_last"], r.json()["version_max_age_days"]) == (5, 90)
    r = await _patch(world, ds, version_keep_last=None)  # explicit null = keep all
    assert (r.json()["version_keep_last"], r.json()["version_max_age_days"]) == (None, 90)
    got = await world.client.get(f"/api/v1/datasets/{ds}")
    assert got.json()["version_max_age_days"] == 90
    assert r.json()["schema_version"] == 1  # retention never bumps the schema version


@pytest.mark.asyncio
async def test_dataset_retention_audit_names_fields_and_noop_is_silent(world: World) -> None:
    ds = await _dataset(world)
    assert (await _patch(world, ds, version_keep_last=3)).status_code == 200
    rows = await _dataset_audits(ds)
    assert len(rows) == 1 and (rows[0].metadata_ or {})["changed"] == ["version_keep_last"]
    assert (await _patch(world, ds, version_keep_last=3)).status_code == 200  # same value
    assert (
        await _patch(world, ds, version_keep_last=None, version_max_age_days=None)
    ).status_code == 200
    rows = await _dataset_audits(ds)
    assert len(rows) == 2
    assert sorted((r.metadata_ or {})["changed"] for r in rows) == [["version_keep_last"]] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"version_keep_last": 0},
        {"version_keep_last": -1},
        {"version_max_age_days": 0},
        {"version_keep_last": "5"},
        {"version_max_age_days": True},
        {"version_keep_last": 1.5},
        {"version_keep_last": 10_000_000},
        {},
    ],
)
async def test_dataset_retention_invalid_values_rejected(
    world: World, body: dict[str, Any]
) -> None:
    ds = await _dataset(world)
    r = await _patch(world, ds, **body)
    assert r.status_code == 422, (body, r.text)
    got = await world.client.get(f"/api/v1/datasets/{ds}")
    assert got.json()["version_keep_last"] is None


@pytest.mark.asyncio
async def test_dataset_retention_requires_manager(world: World) -> None:
    ds = await _dataset(world)
    client = await _member_client(world.org_id, OrgRole.ANALYST)
    try:
        r = await client.patch(
            f"/api/v1/datasets/{ds}", json={"version_keep_last": 1}, headers=_csrf(client)
        )
        assert r.status_code == 403
    finally:
        await client.aclose()
