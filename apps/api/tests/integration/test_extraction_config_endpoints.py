"""Phase 7 stage 3: scraper `configuration["extraction"]` is validated at
write time against the dataset it references (ADR-016), including tenant
isolation: a scraper can only point at a dataset of its own project.

Real PostgreSQL + Redis. Datasets are inserted directly because the dataset
API arrives in stage 5.

Status as authored: UNVERIFIED in the authoring sandbox (no Postgres/Redis).
"""

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from app.core.database import AsyncSessionLocal
from app.main import app
from app.models.dataset import Dataset
from httpx import ASGITransport, AsyncClient

pytestmark = pytest.mark.integration

STRONG_PASSWORD = "correct horse battery staple 42!"

SCHEMA_DEF = {
    "fields": {
        "sku": {"type": "string", "required": True},
        "price": {"type": "number"},
    },
    "key_fields": ["sku"],
}


def _slug(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _csrf(client: AsyncClient) -> dict[str, str]:
    token = client.cookies.get("csrf_token")
    assert token
    return {"X-CSRF-Token": token}


class World:
    def __init__(self, client: AsyncClient, org_id: str, project_id: str) -> None:
        self.client = client
        self.org_id = org_id
        self.project_id = project_id

    async def dataset(self, *, project_id: str | None = None, schema: Any = None) -> str:
        async with AsyncSessionLocal() as db:
            ds = Dataset(
                id=uuid.uuid4(),
                organization_id=uuid.UUID(self.org_id),
                project_id=uuid.UUID(project_id or self.project_id),
                name="D",
                slug=_slug("d"),
                schema_definition=schema or SCHEMA_DEF,
                schema_version=1,
            )
            db.add(ds)
            await db.commit()
            return str(ds.id)

    def extraction(self, dataset_id: str, **over: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "dataset_id": dataset_id,
            "parser": "html",
            "record_selector": "div.product",
            "fields": {"sku": {"selector": ".sku"}, "price": {"selector": ".price"}},
        }
        base.update(over)
        return base

    def create(self, extraction: Any, engine: str = "HTTP") -> Any:
        return self.client.post(
            f"/api/v1/projects/{self.project_id}/scrapers",
            json={
                "name": "S",
                "slug": _slug("s"),
                "engine": engine,
                "configuration": {"engine": engine, "extraction": extraction},
            },
            headers=_csrf(self.client),
        )

    async def plain_scraper(self) -> dict[str, Any]:
        r = await self.client.post(
            f"/api/v1/projects/{self.project_id}/scrapers",
            json={"name": "S", "slug": _slug("s"), "engine": "HTTP"},
            headers=_csrf(self.client),
        )
        assert r.status_code == 201, r.text
        created: dict[str, Any] = r.json()
        return created

    def patch(self, scraper_id: str, extraction: Any) -> Any:
        return self.client.patch(
            f"/api/v1/scrapers/{scraper_id}",
            json={"configuration": {"engine": "HTTP", "extraction": extraction}},
            headers=_csrf(self.client),
        )


async def _build_world(client: AsyncClient) -> World:
    email = f"user-{uuid.uuid4().hex[:12]}@wdp-test-mail.com"
    r = await client.post(
        "/api/v1/auth/register", json={"email": email, "password": STRONG_PASSWORD, "name": "U"}
    )
    assert r.status_code == 201, r.text
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": STRONG_PASSWORD})
    assert r.status_code == 200, r.text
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


def _issues(resp: Any) -> set[tuple[str, str]]:
    assert resp.status_code == 422, resp.text
    return {(i["path"], i["code"]) for i in resp.json()["detail"]}


@pytest.mark.asyncio
async def test_valid_extraction_is_accepted_and_stored(world: World) -> None:
    ds = await world.dataset()
    r = await world.create(world.extraction(ds))
    assert r.status_code == 201, r.text
    assert r.json()["configuration"]["extraction"]["dataset_id"] == ds


@pytest.mark.asyncio
async def test_plain_scraper_has_no_extraction_key(world: World) -> None:
    created = await world.plain_scraper()
    assert "extraction" not in created["configuration"]


@pytest.mark.asyncio
async def test_unknown_dataset_is_422(world: World) -> None:
    r = await world.create(world.extraction(str(uuid.uuid4())))
    assert _issues(r) == {("$.extraction.dataset_id", "dataset_not_found")}


@pytest.mark.asyncio
async def test_other_tenants_dataset_looks_exactly_like_a_missing_one(world: World) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as other:
        theirs = await _build_world(other)
        foreign = await theirs.dataset()
    missing = await world.create(world.extraction(str(uuid.uuid4())))
    foreign_resp = await world.create(world.extraction(foreign))
    assert (
        _issues(foreign_resp)
        == _issues(missing)
        == {("$.extraction.dataset_id", "dataset_not_found")}
    )
    assert foreign_resp.json() == {
        **missing.json(),
    }, "responses must not differ in a way that confirms the foreign id exists"


@pytest.mark.asyncio
async def test_dataset_of_another_project_in_the_same_org_is_refused(world: World) -> None:
    h = _csrf(world.client)
    r = await world.client.post(
        f"/api/v1/projects?organization_id={world.org_id}",
        json={"name": "P2", "slug": _slug("p")},
        headers=h,
    )
    other_project = r.json()["id"]
    ds = await world.dataset(project_id=other_project)
    r = await world.create(world.extraction(ds))
    assert _issues(r) == {("$.extraction.dataset_id", "dataset_not_found")}


@pytest.mark.asyncio
async def test_bad_dataset_id_and_missing_fields_are_422(world: World) -> None:
    assert ("$.extraction.dataset_id", "invalid_value") in _issues(
        await world.create(world.extraction("not-a-uuid"))
    )
    ds = await world.dataset()
    assert ("$.extraction.fields", "required") in _issues(
        await world.create(world.extraction(ds, fields={}))
    )


@pytest.mark.asyncio
async def test_field_rules_must_name_fields_of_the_dataset_schema(world: World) -> None:
    ds = await world.dataset()
    r = await world.create(world.extraction(ds, fields={"sku": {"selector": "b"}, "ghost": {}}))
    assert ("$.extraction.fields.ghost", "unknown_field") in _issues(r)


@pytest.mark.asyncio
async def test_invalid_selector_attr_and_unknown_keys_are_422(world: World) -> None:
    ds = await world.dataset()
    r = await world.create(
        world.extraction(
            ds,
            record_selector="div[",
            fields={"sku": {"selector": "(((", "attr": "on click", "evil": 1}},
            surprise=True,
        )
    )
    got = _issues(r)
    assert ("$.extraction.record_selector", "invalid_value") in got
    assert ("$.extraction.fields.sku.selector", "invalid_value") in got
    assert ("$.extraction.fields.sku.attr", "invalid_value") in got
    assert ("$.extraction.fields.sku.evil", "unknown_key") in got
    assert ("$.extraction.surprise", "unknown_key") in got


@pytest.mark.asyncio
async def test_errors_never_echo_submitted_values(world: World) -> None:
    ds = await world.dataset()
    marker = "ZZ-SENTINEL-VALUE"
    r = await world.create(world.extraction(ds, record_selector=marker + "["))
    assert r.status_code == 422
    assert marker not in r.text


@pytest.mark.asyncio
async def test_a_corrupt_dataset_schema_is_reported_not_crashed(world: World) -> None:
    ds = await world.dataset(schema={"fields": {"A B": {"type": "nope"}}})
    r = await world.create(world.extraction(ds))
    assert _issues(r) == {("$.extraction.dataset_id", "dataset_schema_invalid")}


@pytest.mark.asyncio
async def test_extraction_is_http_engine_only(world: World) -> None:
    ds = await world.dataset()
    r = await world.create(world.extraction(ds), engine="BROWSER")
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_oversized_extraction_is_422(world: World) -> None:
    ds = await world.dataset()
    r = await world.create(world.extraction(ds, record_selector="a" * 70_000))
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_patch_validates_and_bumps_version_only_on_success(world: World) -> None:
    scraper = await world.plain_scraper()
    sid = scraper["id"]
    before = scraper["version"]
    ds = await world.dataset()

    bad = await world.patch(sid, world.extraction(str(uuid.uuid4())))
    assert _issues(bad) == {("$.extraction.dataset_id", "dataset_not_found")}
    unchanged = await world.client.get(f"/api/v1/scrapers/{sid}")
    assert unchanged.json()["version"] == before
    assert "extraction" not in unchanged.json()["configuration"]

    ok = await world.patch(sid, world.extraction(ds))
    assert ok.status_code == 200, ok.text
    assert ok.json()["version"] == before + 1
    assert ok.json()["configuration"]["extraction"]["dataset_id"] == ds


@pytest.mark.asyncio
async def test_patch_cannot_use_another_tenants_dataset(world: World) -> None:
    sid = (await world.plain_scraper())["id"]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as other:
        foreign = await (await _build_world(other)).dataset()
    r = await world.patch(sid, world.extraction(foreign))
    assert _issues(r) == {("$.extraction.dataset_id", "dataset_not_found")}


@pytest.mark.asyncio
async def test_removing_extraction_with_a_plain_configuration_patch(world: World) -> None:
    ds = await world.dataset()
    created = await world.create(world.extraction(ds))
    sid = created.json()["id"]
    r = await world.client.patch(
        f"/api/v1/scrapers/{sid}",
        json={"configuration": {"engine": "HTTP"}},
        headers=_csrf(world.client),
    )
    assert r.status_code == 200, r.text
    assert "extraction" not in r.json()["configuration"]
