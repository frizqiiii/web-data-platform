"""Phase 5d: execution endpoints against real PostgreSQL + Redis (sessions).

The broker is replaced by a recording fake via `app.dependency_overrides`
(`get_task_sender`); the real-broker path is covered by
apps/worker/tests/tasks/test_api_execute_e2e.py.

Status as authored: UNVERIFIED in the authoring sandbox (no Postgres/Redis).
"""

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from app.api.deps import get_task_sender
from app.core.database import AsyncSessionLocal
from app.core.security import hash_password
from app.main import app
from app.models.audit_log import AuditLog
from app.models.organization_member import OrganizationMember, OrgRole
from app.models.scrape_run import ScrapeRun
from app.models.user import User
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

pytestmark = pytest.mark.integration

STRONG_PASSWORD = "correct horse battery staple 42!"
FORBIDDEN_RUN_KEYS = {"safe_response_headers", "traceback", "dead_letter", "dead_letters"}


class RecordingSender:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[tuple[str, list[Any], str]] = []

    def send_task(self, name: str, args: list[Any], queue: str) -> Any:
        if self.fail:
            raise ConnectionError("broker down")
        self.sent.append((name, args, queue))


@pytest.fixture
def sender() -> Any:
    fake = RecordingSender()
    app.dependency_overrides[get_task_sender] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_task_sender, None)


def _email() -> str:
    return f"user-{uuid.uuid4().hex[:12]}@wdp-test-mail.com"


def _slug(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _csrf(client: AsyncClient) -> dict[str, str]:
    token = client.cookies.get("csrf_token")
    assert token
    return {"X-CSRF-Token": token}


async def _register_login(client: AsyncClient, email: str | None = None) -> str:
    email = email or _email()
    r = await client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": STRONG_PASSWORD, "name": "U"},
    )
    assert r.status_code == 201, r.text
    r = await client.post("/api/v1/auth/login", json={"email": email, "password": STRONG_PASSWORD})
    assert r.status_code == 200, r.text
    return email


class World:
    def __init__(
        self, client: AsyncClient, org_id: str, scraper_id: str, project_id: str, email: str
    ) -> None:
        self.email = email
        self.client = client
        self.org_id = org_id
        self.scraper_id = scraper_id
        self.project_id = project_id

    def execute(self, **kw: Any) -> Any:
        return self.client.post(
            f"/api/v1/scrapers/{self.scraper_id}/execute", headers=_csrf(self.client), **kw
        )


async def _build_world(client: AsyncClient, *, active: bool = True, targets: int = 1) -> World:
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
    r = await client.patch(f"/api/v1/projects/{project_id}", json={"status": "ACTIVE"}, headers=h)
    assert r.status_code == 200, r.text
    r = await client.post(
        f"/api/v1/projects/{project_id}/scrapers",
        json={"name": "S", "slug": _slug("s"), "engine": "HTTP"},
        headers=h,
    )
    scraper_id = r.json()["id"]
    if active:
        r = await client.patch(
            f"/api/v1/scrapers/{scraper_id}", json={"status": "ACTIVE"}, headers=h
        )
        assert r.status_code == 200, r.text
    for i in range(targets):
        r = await client.post(
            f"/api/v1/scrapers/{scraper_id}/targets",
            json={"url": f"https://example.com/p{i}"},
            headers=h,
        )
        assert r.status_code == 201, r.text
    return World(client, org_id, scraper_id, project_id, email)


@pytest_asyncio.fixture(loop_scope="session")
async def world(sender: RecordingSender) -> AsyncIterator[World]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        yield await _build_world(client)


async def _member_client(org_id: str, role: OrgRole) -> AsyncClient:
    """A logged-in client whose user is a member of `org_id` with `role`.
    Membership is written directly: no invite API exists yet."""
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


# --- execute -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_execute_creates_queued_job_and_publishes_run_ids_only(
    world: World, sender: RecordingSender
) -> None:
    r = await world.execute()
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "QUEUED"
    assert body["idempotent_replay"] is False
    assert body["undelivered_runs"] == 0
    assert len(body["run_ids"]) == 1
    assert [a for _, a, _ in sender.sent] == [[rid] for rid in body["run_ids"]]
    assert {q for _, _, q in sender.sent} == {"scrape.default"}


@pytest.mark.asyncio
async def test_execute_requires_csrf_and_auth(world: World) -> None:
    r = await world.client.post(f"/api/v1/scrapers/{world.scraper_id}/execute")
    assert r.status_code == 403
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as anon:
        r = await anon.post(f"/api/v1/scrapers/{world.scraper_id}/execute")
        assert r.status_code == 401


@pytest.mark.asyncio
async def test_execute_role_matrix(world: World) -> None:
    for role, expected in (
        (OrgRole.VIEWER, 403),
        (OrgRole.ANALYST, 403),
        (OrgRole.OPERATOR, 202),
    ):
        client = await _member_client(world.org_id, role)
        try:
            r = await client.post(
                f"/api/v1/scrapers/{world.scraper_id}/execute", headers=_csrf(client)
            )
            assert r.status_code == expected, (role, r.text)
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_execute_cross_tenant_is_404(world: World, sender: RecordingSender) -> None:
    outsider = await _outsider()
    try:
        r = await outsider.post(
            f"/api/v1/scrapers/{world.scraper_id}/execute", headers=_csrf(outsider)
        )
        assert r.status_code == 404
        assert sender.sent == []
    finally:
        await outsider.aclose()


@pytest.mark.asyncio
async def test_execute_suspended_user_denied(world: World) -> None:
    async with AsyncSessionLocal() as db:
        await db.execute(update(User).values(is_active=False).where(User.email == world.email))
        await db.commit()
    r = await world.execute()
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_execute_conflicts(sender: RecordingSender) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        draft = await _build_world(client, active=False)
        assert (await draft.execute()).status_code == 409
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        empty = await _build_world(client, targets=0)
        assert (await empty.execute()).status_code == 409
    assert sender.sent == []


@pytest.mark.asyncio
async def test_idempotent_replay_returns_same_job_without_republish(
    world: World, sender: RecordingSender
) -> None:
    h = {**_csrf(world.client), "Idempotency-Key": f"k-{uuid.uuid4().hex}"}
    first = await world.client.post(f"/api/v1/scrapers/{world.scraper_id}/execute", headers=h)
    assert first.status_code == 202, first.text
    again = await world.client.post(f"/api/v1/scrapers/{world.scraper_id}/execute", headers=h)
    assert again.status_code == 200, again.text
    assert again.json()["id"] == first.json()["id"]
    assert again.json()["idempotent_replay"] is True
    assert len(sender.sent) == 1


@pytest.mark.asyncio
async def test_idempotency_key_reused_for_other_scraper_is_409(
    world: World,
) -> None:
    h = {**_csrf(world.client), "Idempotency-Key": f"k-{uuid.uuid4().hex}"}
    assert (
        await world.client.post(f"/api/v1/scrapers/{world.scraper_id}/execute", headers=h)
    ).status_code == 202
    r = await world.client.post(
        f"/api/v1/projects/{world.project_id}/scrapers",
        json={"name": "S2", "slug": _slug("s"), "engine": "HTTP"},
        headers=_csrf(world.client),
    )
    other = r.json()["id"]
    await world.client.patch(
        f"/api/v1/scrapers/{other}", json={"status": "ACTIVE"}, headers=_csrf(world.client)
    )
    await world.client.post(
        f"/api/v1/scrapers/{other}/targets",
        json={"url": "https://example.com/x"},
        headers=_csrf(world.client),
    )
    r = await world.client.post(f"/api/v1/scrapers/{other}/execute", headers=h)
    assert r.status_code == 409, r.text


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["", "x" * 129])
async def test_invalid_idempotency_key_is_422(world: World, key: str) -> None:
    h = {**_csrf(world.client), "Idempotency-Key": key}
    r = await world.client.post(f"/api/v1/scrapers/{world.scraper_id}/execute", headers=h)
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_job_triggered_audit_row_has_no_raw_key(world: World) -> None:
    raw_key = f"secret-key-{uuid.uuid4().hex}"
    h = {**_csrf(world.client), "Idempotency-Key": raw_key}
    r = await world.client.post(f"/api/v1/scrapers/{world.scraper_id}/execute", headers=h)
    job_id = r.json()["id"]
    async with AsyncSessionLocal() as db:
        rows = (
            (
                await db.execute(
                    select(AuditLog).where(
                        AuditLog.action == "JOB_TRIGGERED", AuditLog.resource_id == job_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    row = rows[0]
    assert str(row.organization_id) == world.org_id
    assert row.user_id is not None
    assert row.resource_type == "job"
    assert row.metadata_ == {
        "scraper_id": world.scraper_id,
        "run_count": 1,
        "idempotent": True,
    }
    assert raw_key not in str(row.metadata_)


@pytest.mark.asyncio
async def test_publish_failure_still_returns_202_and_runs_stay_queued(world: World) -> None:
    broken = RecordingSender(fail=True)
    app.dependency_overrides[get_task_sender] = lambda: broken
    r = await world.execute()
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["undelivered_runs"] == 1
    async with AsyncSessionLocal() as db:
        statuses = (
            (
                await db.execute(
                    select(ScrapeRun.status).where(ScrapeRun.id == uuid.UUID(body["run_ids"][0]))
                )
            )
            .scalars()
            .all()
        )
    assert statuses == ["QUEUED"]


# --- reads -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_job_and_run_reads_and_no_sensitive_fields(world: World) -> None:
    job_id = (await world.execute()).json()["id"]
    c = world.client
    assert (await c.get(f"/api/v1/jobs/{job_id}")).json()["id"] == job_id
    runs = (await c.get(f"/api/v1/jobs/{job_id}/runs")).json()
    assert len(runs) == 1
    assert FORBIDDEN_RUN_KEYS.isdisjoint(runs[0])
    assert runs[0]["status"] == "QUEUED"
    assert runs[0]["error"] is None
    single = (await c.get(f"/api/v1/runs/{runs[0]['id']}")).json()
    assert single["id"] == runs[0]["id"]
    assert FORBIDDEN_RUN_KEYS.isdisjoint(single)


@pytest.mark.asyncio
async def test_viewer_can_read_but_not_execute(world: World) -> None:
    job_id = (await world.execute()).json()["id"]
    viewer = await _member_client(world.org_id, OrgRole.VIEWER)
    try:
        assert (await viewer.get(f"/api/v1/jobs/{job_id}")).status_code == 200
        assert (await viewer.get(f"/api/v1/jobs/{job_id}/runs")).status_code == 200
        assert (await viewer.get(f"/api/v1/jobs?organization_id={world.org_id}")).status_code == 200
    finally:
        await viewer.aclose()


@pytest.mark.asyncio
async def test_reads_cross_tenant_idor_are_404(world: World) -> None:
    job_id = (await world.execute()).json()["id"]
    run_id = (await world.client.get(f"/api/v1/jobs/{job_id}/runs")).json()[0]["id"]
    outsider = await _outsider()
    try:
        assert (await outsider.get(f"/api/v1/jobs/{job_id}")).status_code == 404
        assert (await outsider.get(f"/api/v1/jobs/{job_id}/runs")).status_code == 404
        assert (await outsider.get(f"/api/v1/runs/{run_id}")).status_code == 404
        assert (
            await outsider.get(f"/api/v1/jobs?organization_id={world.org_id}")
        ).status_code == 404
        # unknown ids look identical to forbidden ones
        assert (await outsider.get(f"/api/v1/jobs/{uuid.uuid4()}")).status_code == 404
    finally:
        await outsider.aclose()


@pytest.mark.asyncio
async def test_list_does_not_leak_other_orgs_even_with_foreign_scraper_id(
    world: World, sender: RecordingSender
) -> None:
    await world.execute()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as other:
        w2 = await _build_world(other)
        await w2.execute()
        r = await other.get(
            f"/api/v1/jobs?organization_id={w2.org_id}&scraper_id={world.scraper_id}"
        )
        assert r.status_code == 200
        assert r.json() == []


@pytest.mark.asyncio
async def test_list_filters_and_pagination(world: World) -> None:
    for _ in range(3):
        assert (await world.execute()).status_code == 202
    c = world.client
    base = f"/api/v1/jobs?organization_id={world.org_id}"
    assert len((await c.get(base)).json()) == 3
    assert len((await c.get(f"{base}&limit=2")).json()) == 2
    assert len((await c.get(f"{base}&limit=2&offset=2")).json()) == 1
    assert len((await c.get(f"{base}&scraper_id={world.scraper_id}")).json()) == 3
    assert len((await c.get(f"{base}&status=QUEUED")).json()) == 3
    assert (await c.get(f"{base}&status=SUCCEEDED")).json() == []
    assert (await c.get(f"{base}&status=BOGUS")).status_code == 422
    assert (await c.get(f"{base}&limit=201")).status_code == 422
    assert (await c.get(f"{base}&limit=0")).status_code == 422
