"""Phase 7 stage 5: dataset CRUD + records/extraction read API (ADR-016).

Real PostgreSQL + Redis. Records, runs and extraction summaries are seeded
through the ORM (the worker writes them in production), so no DNS/network.

Status as authored: UNVERIFIED in the authoring sandbox (no Postgres/Redis).
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from app.core.database import AsyncSessionLocal
from app.core.security import hash_password
from app.main import app
from app.models.audit_log import AuditLog
from app.models.dataset import Dataset
from app.models.extracted_record import ExtractedRecord
from app.models.job import Job
from app.models.organization_member import OrganizationMember, OrgRole
from app.models.record_validation_failure import RecordValidationFailure
from app.models.run_extraction import RunExtraction
from app.models.scrape_run import ScrapeRun
from app.models.user import User
from app.services.dataset_service import MAX_DATASETS_PER_PROJECT
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

pytestmark = pytest.mark.integration

STRONG_PASSWORD = "correct horse battery staple 42!"

SCHEMA: dict[str, Any] = {
    "fields": {"sku": {"type": "string", "required": True}, "price": {"type": "number"}},
    "key_fields": ["sku"],
}


def _slug(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@wdp-test-mail.com"


def _csrf(client: AsyncClient) -> dict[str, str]:
    token = client.cookies.get("csrf_token")
    assert token
    return {"X-CSRF-Token": token}


async def _register_login(client: AsyncClient) -> None:
    email = _email()
    r = await client.post(
        "/api/v1/auth/register", json={"email": email, "password": STRONG_PASSWORD, "name": "U"}
    )
    assert r.status_code == 201, r.text
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": STRONG_PASSWORD})
    assert r.status_code == 200, r.text


class World:
    def __init__(self, client: AsyncClient, org_id: str, project_id: str) -> None:
        self.client = client
        self.org_id = org_id
        self.project_id = project_id

    def create(self, client: AsyncClient | None = None, **over: Any) -> Any:
        c = client or self.client
        body: dict[str, Any] = {
            "name": "Products",
            "slug": _slug("ds"),
            "schema_definition": SCHEMA,
            **over,
        }
        return c.post(f"/api/v1/projects/{self.project_id}/datasets", json=body, headers=_csrf(c))

    async def new(self, **over: Any) -> dict[str, Any]:
        r = await self.create(**over)
        assert r.status_code == 201, r.text
        created: dict[str, Any] = r.json()
        return created

    def patch(self, dataset_id: str, client: AsyncClient | None = None, **body: Any) -> Any:
        c = client or self.client
        return c.patch(f"/api/v1/datasets/{dataset_id}", json=body, headers=_csrf(c))

    async def scraper_using(self, dataset_id: str, fields: dict[str, Any] | None = None) -> str:
        r = await self.client.post(
            f"/api/v1/projects/{self.project_id}/scrapers",
            json={
                "name": "S",
                "slug": _slug("s"),
                "engine": "HTTP",
                "configuration": {
                    "engine": "HTTP",
                    "extraction": {
                        "dataset_id": dataset_id,
                        "parser": "html",
                        "record_selector": "div.p",
                        "fields": fields
                        or {"sku": {"selector": ".sku"}, "price": {"selector": ".price"}},
                    },
                },
            },
            headers=_csrf(self.client),
        )
        assert r.status_code == 201, r.text
        return str(r.json()["id"])


async def _build_world(client: AsyncClient) -> World:
    await _register_login(client)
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
    r = await client.patch(f"/api/v1/projects/{project_id}", json={"status": "ACTIVE"}, headers=h)
    assert r.status_code == 200, r.text
    return World(client, org_id, project_id)


@pytest_asyncio.fixture(loop_scope="session")
async def world() -> AsyncIterator[World]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        yield await _build_world(client)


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


async def _audit_rows(action: str, dataset_id: str) -> list[AuditLog]:
    async with AsyncSessionLocal() as db:
        rows = await db.scalars(
            select(AuditLog).where(AuditLog.action == action, AuditLog.resource_id == dataset_id)
        )
        return list(rows.all())


async def _seed_records(
    w: World, dataset_id: str, rows: list[tuple[str, int, dict[str, Any]]]
) -> None:
    async with AsyncSessionLocal() as db:
        for key, version, data in rows:
            db.add(
                ExtractedRecord(
                    id=uuid.uuid4(),
                    organization_id=uuid.UUID(w.org_id),
                    dataset_id=uuid.UUID(dataset_id),
                    record_key=key,
                    version=version,
                    data=data,
                    content_hash=uuid.uuid4().hex + uuid.uuid4().hex,
                    schema_version=1,
                    scraper_version=1,
                    extracted_at=datetime.now(UTC),
                )
            )
        await db.commit()


async def _seed_run(w: World, dataset_id: str, *, with_summary: bool = True) -> str:
    """A QUEUED run (+ optional extraction summary and two failures) written
    directly; needs a scraper for the Job FK."""
    scraper_id = await w.scraper_using(dataset_id)
    async with AsyncSessionLocal() as db:
        job = Job(
            id=uuid.uuid4(),
            organization_id=uuid.UUID(w.org_id),
            project_id=uuid.UUID(w.project_id),
            scraper_id=uuid.UUID(scraper_id),
            scraper_version=1,
        )
        db.add(job)
        await db.flush()
        run = ScrapeRun(
            id=uuid.uuid4(),
            job_id=job.id,
            organization_id=uuid.UUID(w.org_id),
            target_url="https://example.com/",
            attempt_number=1,
            status="QUEUED",
            engine="HTTP",
        )
        db.add(run)
        await db.flush()
        if with_summary:
            db.add(
                RunExtraction(
                    scrape_run_id=run.id,
                    organization_id=uuid.UUID(w.org_id),
                    dataset_id=uuid.UUID(dataset_id),
                    schema_version=1,
                    records_found=5,
                    records_invalid=2,
                    records_duplicate=0,
                    records_unchanged=1,
                    records_created=2,
                    records_updated=0,
                    failures_truncated=False,
                    source_content_hash="a" * 64,
                    source_content_length=123,
                )
            )
            for idx in (7, 3):  # inserted out of order on purpose
                db.add(
                    RecordValidationFailure(
                        id=uuid.uuid4(),
                        organization_id=uuid.UUID(w.org_id),
                        dataset_id=uuid.UUID(dataset_id),
                        scrape_run_id=run.id,
                        schema_version=1,
                        record_index=idx,
                        errors=[{"path": "$.sku", "code": "required"}],
                    )
                )
        await db.commit()
        return str(run.id)


# --- create ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_201_tenant_ids_from_project_and_client_ids_ignored(world: World) -> None:
    other = str(uuid.uuid4())
    r = await world.create(organization_id=other, project_id=other, schema_version=99)
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["organization_id"] == world.org_id
    assert b["project_id"] == world.project_id
    assert b["schema_version"] == 1
    assert b["schema_definition"] == SCHEMA


@pytest.mark.asyncio
async def test_create_slug_conflict_409(world: World) -> None:
    slug = _slug("dup")
    assert (await world.create(slug=slug)).status_code == 201
    assert (await world.create(slug=slug)).status_code == 409


@pytest.mark.asyncio
async def test_create_invalid_schema_422_paths_and_codes_only(world: World) -> None:
    r = await world.create(
        schema_definition={"fields": {"a": {"type": "bogus"}}, "key_fields": ["missing"]}
    )
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail and all(set(i) == {"path", "code"} for i in detail)


@pytest.mark.asyncio
async def test_create_rejects_blank_name_bad_slug_and_oversized_schema(world: World) -> None:
    assert (await world.create(name="   ")).status_code == 422
    assert (await world.create(slug="Bad Slug")).status_code == 422
    huge = {"fields": {"a": {"type": "string"}}, "pad": "x" * 70_000}
    assert (await world.create(schema_definition=huge)).status_code == 422


@pytest.mark.asyncio
async def test_create_requires_auth_and_csrf(world: World) -> None:
    anon = AsyncClient(transport=ASGITransport(app=app), base_url="https://test")
    body = {"name": "x", "slug": _slug("a"), "schema_definition": SCHEMA}
    r = await anon.post(f"/api/v1/projects/{world.project_id}/datasets", json=body)
    assert r.status_code == 401
    r = await world.client.post(f"/api/v1/projects/{world.project_id}/datasets", json=body)
    assert r.status_code == 403  # no CSRF header
    await anon.aclose()


@pytest.mark.asyncio
async def test_create_limit_per_project_409(world: World) -> None:
    async with AsyncSessionLocal() as db:
        have = await db.scalar(
            select(func.count())
            .select_from(Dataset)
            .where(Dataset.project_id == uuid.UUID(world.project_id))
        )
        for _ in range(MAX_DATASETS_PER_PROJECT - (have or 0)):
            db.add(
                Dataset(
                    id=uuid.uuid4(),
                    organization_id=uuid.UUID(world.org_id),
                    project_id=uuid.UUID(world.project_id),
                    name="f",
                    slug=_slug("f"),
                    schema_definition=SCHEMA,
                    schema_version=1,
                )
            )
        await db.commit()
    assert (await world.create()).status_code == 409


# --- roles + tenant isolation -----------------------------------------------


@pytest.mark.asyncio
async def test_role_matrix(world: World) -> None:
    ds = await world.new()
    viewer = await _member_client(world.org_id, OrgRole.VIEWER)
    manager = await _member_client(world.org_id, OrgRole.MANAGER)
    # viewer: reads yes, writes 403
    assert (await viewer.get(f"/api/v1/datasets/{ds['id']}")).status_code == 200
    assert (await viewer.get(f"/api/v1/projects/{world.project_id}/datasets")).status_code == 200
    assert (await world.create(client=viewer)).status_code == 403
    assert (await world.patch(ds["id"], client=viewer, name="n")).status_code == 403
    r = await viewer.delete(f"/api/v1/datasets/{ds['id']}", headers=_csrf(viewer))
    assert r.status_code == 403
    # manager may write
    assert (await world.patch(ds["id"], client=manager, name="by manager")).status_code == 200
    await viewer.aclose()
    await manager.aclose()


@pytest.mark.asyncio
async def test_cross_tenant_is_404_everywhere_and_identical_to_unknown(world: World) -> None:
    ds = await world.new()
    run_id = await _seed_run(world, ds["id"])
    out = await _outsider()
    h = _csrf(out)
    unknown = str(uuid.uuid4())

    async def probe(dataset_id: str, run: str) -> list[int]:
        return [
            (await out.get(f"/api/v1/datasets/{dataset_id}")).status_code,
            (await out.get(f"/api/v1/datasets/{dataset_id}/records")).status_code,
            (
                await out.patch(f"/api/v1/datasets/{dataset_id}", json={"name": "x"}, headers=h)
            ).status_code,
            (await out.delete(f"/api/v1/datasets/{dataset_id}", headers=h)).status_code,
            (await out.get(f"/api/v1/runs/{run}/extraction")).status_code,
            (await out.get(f"/api/v1/runs/{run}/validation-failures")).status_code,
        ]

    assert await probe(ds["id"], run_id) == await probe(unknown, unknown) == [404] * 6
    r = await out.get(f"/api/v1/projects/{world.project_id}/datasets")
    assert r.status_code == 404
    r = await out.post(
        f"/api/v1/projects/{world.project_id}/datasets",
        json={"name": "x", "slug": _slug("x"), "schema_definition": SCHEMA},
        headers=h,
    )
    assert r.status_code == 404
    await out.aclose()


# --- list / get ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_is_project_scoped_and_paginates(world: World) -> None:
    other_world = await _build_world(
        AsyncClient(transport=ASGITransport(app=app), base_url="https://test")
    )
    foreign = await other_world.new()
    for _ in range(3):
        await world.new()
    r = await world.client.get(f"/api/v1/projects/{world.project_id}/datasets?limit=2")
    assert r.status_code == 200
    page1 = r.json()
    assert len(page1) == 2
    page2 = (
        await world.client.get(f"/api/v1/projects/{world.project_id}/datasets?limit=2&offset=2")
    ).json()
    ids = {d["id"] for d in page1 + page2}
    assert foreign["id"] not in ids
    assert len(ids) == len(page1) + len(page2)  # no overlap between pages
    assert all(d["project_id"] == world.project_id for d in page1 + page2)
    assert (
        await world.client.get(f"/api/v1/projects/{world.project_id}/datasets?limit=0")
    ).status_code == 422
    assert (
        await world.client.get(f"/api/v1/projects/{world.project_id}/datasets?limit=201")
    ).status_code == 422


# --- update -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_name_keeps_version_schema_change_bumps(world: World) -> None:
    ds = await world.new()
    r = await world.patch(ds["id"], name="Renamed", description="d")
    assert r.status_code == 200
    assert r.json()["schema_version"] == 1
    new_schema = {
        "fields": {
            "sku": {"type": "string", "required": True},
            "price": {"type": "number"},
            "stock": {"type": "integer"},
        },
        "key_fields": ["sku"],
    }
    r = await world.patch(ds["id"], schema_definition=new_schema)
    assert r.status_code == 200, r.text
    assert r.json()["schema_version"] == 2
    assert r.json()["schema_definition"] == new_schema
    # identical definition = no-op: no bump
    r = await world.patch(ds["id"], schema_definition=new_schema)
    assert r.json()["schema_version"] == 2


@pytest.mark.asyncio
async def test_update_rejects_empty_body_slug_and_invalid_schema(world: World) -> None:
    ds = await world.new()
    assert (await world.patch(ds["id"])).status_code == 422
    r = await world.patch(ds["id"], schema_definition={"fields": {"a": {"type": "bogus"}}})
    assert r.status_code == 422
    r = await world.patch(ds["id"], name="ok", slug="hijack", organization_id=str(uuid.uuid4()))
    assert r.status_code == 200
    assert r.json()["slug"] == ds["slug"]
    assert r.json()["organization_id"] == world.org_id


@pytest.mark.asyncio
async def test_noop_update_writes_no_audit_row(world: World) -> None:
    ds = await world.new()
    assert (await world.patch(ds["id"], name=ds["name"])).status_code == 200
    assert await _audit_rows("DATASET_UPDATED", ds["id"]) == []
    assert (await world.patch(ds["id"], name="changed")).status_code == 200
    rows = await _audit_rows("DATASET_UPDATED", ds["id"])
    assert len(rows) == 1
    meta = rows[0].metadata_
    assert meta is not None
    assert meta["changed"] == ["name"]


@pytest.mark.asyncio
async def test_key_fields_locked_once_records_exist(world: World) -> None:
    ds = await world.new()
    # key fields must be required (key_must_be_required), so price becomes required too
    changed_keys: dict[str, Any] = {
        "fields": {
            "sku": {"type": "string", "required": True},
            "price": {"type": "number", "required": True},
        },
        "key_fields": ["sku", "price"],
    }
    # no records yet: allowed
    assert (await world.patch(ds["id"], schema_definition=changed_keys)).status_code == 200
    await _seed_records(world, ds["id"], [('["a"]', 1, {"sku": "a"})])
    r = await world.patch(ds["id"], schema_definition=SCHEMA)
    assert r.status_code == 409
    # non-key change with records is still fine
    added = {**changed_keys, "fields": {**changed_keys["fields"], "note": {"type": "string"}}}
    assert (await world.patch(ds["id"], schema_definition=added)).status_code == 200


@pytest.mark.asyncio
async def test_schema_change_that_breaks_scraper_is_409_listing_scraper(world: World) -> None:
    ds = await world.new()
    scraper_id = await world.scraper_using(ds["id"])
    without_price = {
        "fields": {"sku": {"type": "string", "required": True}},
        "key_fields": ["sku"],
    }
    r = await world.patch(ds["id"], schema_definition=without_price)
    assert r.status_code == 409, r.text
    assert scraper_id in r.json()["detail"]["scraper_ids"]
    after = (await world.client.get(f"/api/v1/datasets/{ds['id']}")).json()
    assert after["schema_version"] == 1 and after["schema_definition"] == SCHEMA


# --- delete -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_allowed_when_unused_and_audited(world: World) -> None:
    ds = await world.new()
    r = await world.client.delete(f"/api/v1/datasets/{ds['id']}", headers=_csrf(world.client))
    assert r.status_code == 204
    assert (await world.client.get(f"/api/v1/datasets/{ds['id']}")).status_code == 404
    assert len(await _audit_rows("DATASET_DELETED", ds["id"])) == 1


@pytest.mark.asyncio
async def test_delete_blocked_by_records_or_scraper(world: World) -> None:
    with_records = await world.new()
    await _seed_records(world, with_records["id"], [('["a"]', 1, {"sku": "a"})])
    r = await world.client.delete(
        f"/api/v1/datasets/{with_records['id']}", headers=_csrf(world.client)
    )
    assert r.status_code == 409
    assert r.json()["detail"]["has_records"] is True

    used = await world.new()
    sid = await world.scraper_using(used["id"])
    r = await world.client.delete(f"/api/v1/datasets/{used['id']}", headers=_csrf(world.client))
    assert r.status_code == 409
    assert r.json()["detail"]["scraper_ids"] == [sid]
    assert (await world.client.get(f"/api/v1/datasets/{used['id']}")).status_code == 200
    assert await _audit_rows("DATASET_DELETED", used["id"]) == []


@pytest.mark.asyncio
async def test_create_audit_metadata_has_no_schema_contents(world: World) -> None:
    ds = await world.new()
    rows = await _audit_rows("DATASET_CREATED", ds["id"])
    assert len(rows) == 1
    meta = rows[0].metadata_
    assert meta is not None
    assert meta["slug"] == ds["slug"] and meta["schema_version"] == 1
    assert "schema_definition" not in meta and "fields" not in str(meta)


# --- records ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_records_latest_per_key_vs_all_versions_and_key_filter(world: World) -> None:
    ds = await world.new()
    await _seed_records(
        world,
        ds["id"],
        [
            ('["a"]', 1, {"sku": "a", "price": "1"}),
            ('["a"]', 2, {"sku": "a", "price": "2"}),
            ('["a"]', 3, {"sku": "a", "price": "1"}),  # A -> B -> A = 3 versions
            ('["b"]', 1, {"sku": "b", "price": "9"}),
        ],
    )
    base = f"/api/v1/datasets/{ds['id']}/records"
    latest = (await world.client.get(base)).json()
    assert [(r["record_key"], r["version"]) for r in latest] == [('["a"]', 3), ('["b"]', 1)]
    allv = (await world.client.get(f"{base}?all_versions=true")).json()
    assert [(r["record_key"], r["version"]) for r in allv] == [
        ('["a"]', 3),
        ('["a"]', 2),
        ('["a"]', 1),
        ('["b"]', 1),
    ]
    one = (await world.client.get(base, params={"key": '["a"]'})).json()
    assert [r["version"] for r in one] == [3]
    hist = (await world.client.get(base, params={"key": '["a"]', "all_versions": "true"})).json()
    assert [r["version"] for r in hist] == [3, 2, 1]


@pytest.mark.asyncio
async def test_records_pagination_applies_to_distinct_keys(world: World) -> None:
    ds = await world.new()
    await _seed_records(
        world,
        ds["id"],
        [(f'["k{i}"]', v, {"sku": f"k{i}"}) for i in range(3) for v in (1, 2)],
    )
    base = f"/api/v1/datasets/{ds['id']}/records"
    p1 = (await world.client.get(f"{base}?limit=2")).json()
    p2 = (await world.client.get(f"{base}?limit=2&offset=2")).json()
    assert [r["record_key"] for r in p1 + p2] == ['["k0"]', '["k1"]', '["k2"]']
    assert all(r["version"] == 2 for r in p1 + p2)
    assert (await world.client.get(f"{base}?limit=201")).status_code == 422


@pytest.mark.asyncio
async def test_records_never_cross_datasets(world: World) -> None:
    a = await world.new()
    b = await world.new()
    await _seed_records(world, a["id"], [('["x"]', 1, {"sku": "x"})])
    assert (await world.client.get(f"/api/v1/datasets/{b['id']}/records")).json() == []


# --- run extraction ---------------------------------------------------------


@pytest.mark.asyncio
async def test_run_extraction_summary_and_partition(world: World) -> None:
    ds = await world.new()
    run_id = await _seed_run(world, ds["id"])
    r = await world.client.get(f"/api/v1/runs/{run_id}/extraction")
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["dataset_id"] == ds["id"]
    assert b["records_found"] == (
        b["records_invalid"]
        + b["records_duplicate"]
        + b["records_unchanged"]
        + b["records_created"]
        + b["records_updated"]
    )


@pytest.mark.asyncio
async def test_run_without_extraction_is_404_and_failures_empty(world: World) -> None:
    ds = await world.new()
    run_id = await _seed_run(world, ds["id"], with_summary=False)
    assert (await world.client.get(f"/api/v1/runs/{run_id}/extraction")).status_code == 404
    r = await world.client.get(f"/api/v1/runs/{run_id}/validation-failures")
    assert r.status_code == 200 and r.json() == []


@pytest.mark.asyncio
async def test_validation_failures_ordered_paginated_and_value_free(world: World) -> None:
    ds = await world.new()
    run_id = await _seed_run(world, ds["id"])
    r = await world.client.get(f"/api/v1/runs/{run_id}/validation-failures")
    assert [f["record_index"] for f in r.json()] == [3, 7]
    assert all(set(e) == {"path", "code"} for f in r.json() for e in f["errors"])
    r = await world.client.get(f"/api/v1/runs/{run_id}/validation-failures?limit=1&offset=1")
    assert [f["record_index"] for f in r.json()] == [7]
