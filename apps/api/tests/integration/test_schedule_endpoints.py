"""Phase 6 stage 5: schedule CRUD endpoints against real PostgreSQL + Redis.

Status as authored: UNVERIFIED in the authoring sandbox (no Postgres/Redis).
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from app.api.deps import get_task_sender
from app.core.database import AsyncSessionLocal
from app.core.security import hash_password
from app.main import app
from app.models.audit_log import AuditLog
from app.models.job import Job
from app.models.organization_member import OrganizationMember, OrgRole
from app.models.schedule import Schedule
from app.models.user import User
from app.services.schedule_service import MAX_SCHEDULES_PER_SCRAPER
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update

pytestmark = pytest.mark.integration

STRONG_PASSWORD = "correct horse battery staple 42!"
CRON = "0 9 * * *"


class RecordingSender:
    """Stands in for the broker: these tests never publish for real."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, list[Any], str]] = []

    def send_task(self, name: str, args: list[Any], queue: str) -> Any:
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


async def _register_login(client: AsyncClient) -> str:
    email = _email()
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
        self.client = client
        self.org_id = org_id
        self.scraper_id = scraper_id
        self.project_id = project_id
        self.email = email

    def create(self, client: AsyncClient | None = None, **body: Any) -> Any:
        c = client or self.client
        payload = {"cron_expression": CRON, "timezone": "Asia/Jakarta", **body}
        return c.post(
            f"/api/v1/scrapers/{self.scraper_id}/schedules", json=payload, headers=_csrf(c)
        )

    async def new_schedule(self, **body: Any) -> dict[str, Any]:
        r = await self.create(**body)
        assert r.status_code == 201, r.text
        created: dict[str, Any] = r.json()
        return created


async def _build_world(client: AsyncClient) -> World:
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
    r = await client.patch(f"/api/v1/scrapers/{scraper_id}", json={"status": "ACTIVE"}, headers=h)
    assert r.status_code == 200, r.text
    return World(client, org_id, scraper_id, project_id, email)


@pytest_asyncio.fixture(loop_scope="session")
async def world() -> AsyncIterator[World]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        yield await _build_world(client)


async def _member_client(org_id: str, role: OrgRole) -> AsyncClient:
    """Logged-in client whose user is a member of `org_id` with `role`
    (written directly: no invite API exists yet)."""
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


async def _audit_rows(action: str, schedule_id: str) -> list[AuditLog]:
    async with AsyncSessionLocal() as db:
        rows = await db.scalars(
            select(AuditLog).where(AuditLog.action == action, AuditLog.resource_id == schedule_id)
        )
        return list(rows.all())


# --- create ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_returns_201_with_future_next_run_and_tenant_ids(world: World) -> None:
    r = await world.create()
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["organization_id"] == world.org_id
    assert b["project_id"] == world.project_id
    assert b["scraper_id"] == world.scraper_id
    assert (b["cron_expression"], b["timezone"], b["enabled"]) == (CRON, "Asia/Jakarta", True)
    assert (b["misfire_policy"], b["misfire_grace_seconds"]) == ("SKIP", 3600)
    assert b["last_run_at"] is None
    assert datetime.fromisoformat(b["next_run_at"]) > datetime.now(UTC)


@pytest.mark.asyncio
async def test_create_disabled_has_no_next_run(world: World) -> None:
    b = await world.new_schedule(enabled=False)
    assert b["enabled"] is False
    assert b["next_run_at"] is None


@pytest.mark.asyncio
async def test_create_ignores_client_supplied_tenant_fields(world: World) -> None:
    other_org = str(uuid.uuid4())
    b = await world.new_schedule(organization_id=other_org, project_id=other_org)
    assert b["organization_id"] == world.org_id
    assert b["project_id"] == world.project_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"cron_expression": "* * * *"},
        {"cron_expression": "@daily"},
        {"cron_expression": "61 * * * *"},
        {"cron_expression": "0 0 31 2 *"},  # never fires
        {"timezone": "Mars/Olympus"},
        {"timezone": "../etc/passwd"},
        {"misfire_policy": "ALWAYS"},
        {"misfire_grace_seconds": -5},
    ],
)
async def test_create_rejects_invalid_definitions(world: World, body: dict[str, Any]) -> None:
    r = await world.create(**body)
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_create_requires_csrf_and_auth(world: World) -> None:
    url = f"/api/v1/scrapers/{world.scraper_id}/schedules"
    r = await world.client.post(url, json={"cron_expression": CRON})
    assert r.status_code == 403
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as anon:
        r = await anon.post(url, json={"cron_expression": CRON})
        assert r.status_code == 401


@pytest.mark.asyncio
async def test_create_role_matrix(world: World) -> None:
    for role, expected in (
        (OrgRole.VIEWER, 403),
        (OrgRole.ANALYST, 403),
        (OrgRole.OPERATOR, 403),
        (OrgRole.MANAGER, 201),
    ):
        client = await _member_client(world.org_id, role)
        try:
            r = await world.create(client)
            assert r.status_code == expected, (role, r.text)
        finally:
            await client.aclose()


@pytest.mark.asyncio
async def test_create_audit_row_is_complete_and_secret_free(world: World) -> None:
    b = await world.new_schedule()
    rows = await _audit_rows("SCHEDULE_CREATED", b["id"])
    assert len(rows) == 1
    row = rows[0]
    assert str(row.organization_id) == world.org_id
    assert row.user_id is not None
    assert row.resource_type == "schedule"
    assert row.metadata_ == {
        "scraper_id": world.scraper_id,
        "cron_expression": CRON,
        "timezone": "Asia/Jakarta",
        "enabled": True,
    }


@pytest.mark.asyncio
async def test_create_on_archived_scraper_is_409(world: World) -> None:
    r = await world.client.post(
        f"/api/v1/projects/{world.project_id}/scrapers",
        json={"name": "Old", "slug": _slug("s"), "engine": "HTTP"},
        headers=_csrf(world.client),
    )
    old = r.json()["id"]
    r = await world.client.patch(
        f"/api/v1/scrapers/{old}", json={"status": "ARCHIVED"}, headers=_csrf(world.client)
    )
    assert r.status_code == 200, r.text
    r = await world.client.post(
        f"/api/v1/scrapers/{old}/schedules",
        json={"cron_expression": CRON},
        headers=_csrf(world.client),
    )
    assert r.status_code == 409, r.text


@pytest.mark.asyncio
async def test_per_scraper_schedule_limit_is_409() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
        w = await _build_world(client)
        for _ in range(MAX_SCHEDULES_PER_SCRAPER):
            await w.new_schedule()
        r = await w.create()
        assert r.status_code == 409, r.text


# --- tenant isolation (IDOR) -------------------------------------------------


@pytest.mark.asyncio
async def test_cross_tenant_access_is_404_on_every_route(world: World) -> None:
    sched = await world.new_schedule()
    sid = sched["id"]
    outsider = await _outsider()
    try:
        h = _csrf(outsider)
        base = f"/api/v1/schedules/{sid}"
        responses = [
            await outsider.get(base),
            await outsider.patch(base, json={"timezone": "UTC"}, headers=h),
            await outsider.post(f"{base}/pause", headers=h),
            await outsider.post(f"{base}/resume", headers=h),
            await outsider.delete(base, headers=h),
            await outsider.get(f"/api/v1/scrapers/{world.scraper_id}/schedules"),
            await world.create(outsider),
            await outsider.get(f"/api/v1/schedules?organization_id={world.org_id}"),
        ]
        assert [r.status_code for r in responses] == [404] * len(responses)
        # The schedule is untouched.
        r = await world.client.get(base)
        assert r.status_code == 200
        assert r.json()["enabled"] is True
        assert r.json()["timezone"] == "Asia/Jakarta"
    finally:
        await outsider.aclose()


@pytest.mark.asyncio
async def test_unknown_schedule_id_matches_cross_tenant_response(world: World) -> None:
    outsider = await _outsider()
    try:
        missing = await outsider.get(f"/api/v1/schedules/{uuid.uuid4()}")
        sched = await world.new_schedule()
        foreign = await outsider.get(f"/api/v1/schedules/{sched['id']}")
        assert missing.status_code == foreign.status_code == 404
        assert missing.json() == foreign.json()
    finally:
        await outsider.aclose()


@pytest.mark.asyncio
async def test_org_list_never_leaks_other_organizations() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as c1:
        w1 = await _build_world(c1)
        s1 = await w1.new_schedule()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as c2:
            w2 = await _build_world(c2)
            s2 = await w2.new_schedule()
            ids1 = {
                s["id"]
                for s in (await c1.get(f"/api/v1/schedules?organization_id={w1.org_id}")).json()
            }
            ids2 = {
                s["id"]
                for s in (await c2.get(f"/api/v1/schedules?organization_id={w2.org_id}")).json()
            }
    assert ids1 == {s1["id"]}
    assert ids2 == {s2["id"]}


# --- read --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_viewer_can_read_but_not_write(world: World) -> None:
    sched = await world.new_schedule()
    viewer = await _member_client(world.org_id, OrgRole.VIEWER)
    try:
        assert (await viewer.get(f"/api/v1/schedules/{sched['id']}")).status_code == 200
        r = await viewer.get(f"/api/v1/scrapers/{world.scraper_id}/schedules")
        assert r.status_code == 200
        assert sched["id"] in {s["id"] for s in r.json()}
        h = _csrf(viewer)
        base = f"/api/v1/schedules/{sched['id']}"
        for r in (
            await viewer.patch(base, json={"timezone": "UTC"}, headers=h),
            await viewer.post(f"{base}/pause", headers=h),
            await viewer.post(f"{base}/resume", headers=h),
            await viewer.delete(base, headers=h),
        ):
            assert r.status_code == 403
    finally:
        await viewer.aclose()


@pytest.mark.asyncio
async def test_org_list_filters_and_pagination() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as c:
        w = await _build_world(c)
        on = await w.new_schedule()
        off = await w.new_schedule(enabled=False)
        base = f"/api/v1/schedules?organization_id={w.org_id}"
        both = {s["id"] for s in (await c.get(base)).json()}
        assert both == {on["id"], off["id"]}
        only_on = {s["id"] for s in (await c.get(f"{base}&enabled=true")).json()}
        only_off = {s["id"] for s in (await c.get(f"{base}&enabled=false")).json()}
        assert (only_on, only_off) == ({on["id"]}, {off["id"]})
        by_scraper = (await c.get(f"{base}&scraper_id={uuid.uuid4()}")).json()
        assert by_scraper == []
        page = (await c.get(f"{base}&limit=1")).json()
        assert len(page) == 1
        assert (await c.get(f"{base}&limit=0")).status_code == 422
        assert (await c.get(f"{base}&limit=201")).status_code == 422


# --- update ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_patch_cron_recomputes_next_run_and_audits_changed_fields(world: World) -> None:
    sched = await world.new_schedule(cron_expression="0 9 * * *", timezone="UTC")
    r = await world.client.patch(
        f"/api/v1/schedules/{sched['id']}",
        json={"cron_expression": "*/5 * * * *", "misfire_policy": "RUN_ONCE"},
        headers=_csrf(world.client),
    )
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["cron_expression"] == "*/5 * * * *"
    assert b["misfire_policy"] == "RUN_ONCE"
    nxt = datetime.fromisoformat(b["next_run_at"])
    assert nxt > datetime.now(UTC)
    assert nxt.minute % 5 == 0
    rows = await _audit_rows("SCHEDULE_UPDATED", sched["id"])
    assert len(rows) == 1
    assert rows[0].metadata_ == {
        "scraper_id": world.scraper_id,
        "changed": ["cron_expression", "misfire_policy"],
    }


@pytest.mark.asyncio
async def test_patch_noop_writes_no_audit_row(world: World) -> None:
    sched = await world.new_schedule()
    r = await world.client.patch(
        f"/api/v1/schedules/{sched['id']}",
        json={"timezone": "Asia/Jakarta"},
        headers=_csrf(world.client),
    )
    assert r.status_code == 200
    assert await _audit_rows("SCHEDULE_UPDATED", sched["id"]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [{}, {"cron_expression": "nope"}, {"timezone": "Mars/Olympus"}, {"enabled": False}]
)
async def test_patch_rejects_bad_or_empty_bodies(world: World, body: dict[str, Any]) -> None:
    sched = await world.new_schedule()
    r = await world.client.patch(
        f"/api/v1/schedules/{sched['id']}", json=body, headers=_csrf(world.client)
    )
    # `enabled` is not an accepted field: a body holding only it is empty -> 422.
    assert r.status_code == 422, r.text
    after = (await world.client.get(f"/api/v1/schedules/{sched['id']}")).json()
    assert after["cron_expression"] == sched["cron_expression"]
    assert after["enabled"] is True


@pytest.mark.asyncio
async def test_patch_requires_manager_and_csrf(world: World) -> None:
    sched = await world.new_schedule()
    url = f"/api/v1/schedules/{sched['id']}"
    assert (await world.client.patch(url, json={"timezone": "UTC"})).status_code == 403
    op = await _member_client(world.org_id, OrgRole.OPERATOR)
    try:
        r = await op.patch(url, json={"timezone": "UTC"}, headers=_csrf(op))
        assert r.status_code == 403
    finally:
        await op.aclose()


# --- pause / resume ----------------------------------------------------------


@pytest.mark.asyncio
async def test_pause_then_resume_cycle(world: World) -> None:
    sched = await world.new_schedule()
    url = f"/api/v1/schedules/{sched['id']}"
    h = _csrf(world.client)

    r = await world.client.post(f"{url}/pause", headers=h)
    assert r.status_code == 200, r.text
    assert (r.json()["enabled"], r.json()["next_run_at"]) == (False, None)
    # Pausing again is a no-op: no second audit row.
    assert (await world.client.post(f"{url}/pause", headers=h)).status_code == 200
    assert len(await _audit_rows("SCHEDULE_PAUSED", sched["id"])) == 1

    r = await world.client.post(f"{url}/resume", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] is True
    assert datetime.fromisoformat(r.json()["next_run_at"]) > datetime.now(UTC)
    assert (await world.client.post(f"{url}/resume", headers=h)).status_code == 200
    assert len(await _audit_rows("SCHEDULE_RESUMED", sched["id"])) == 1


@pytest.mark.asyncio
async def test_operator_can_pause_and_resume_but_not_delete(world: World) -> None:
    sched = await world.new_schedule()
    url = f"/api/v1/schedules/{sched['id']}"
    op = await _member_client(world.org_id, OrgRole.OPERATOR)
    try:
        h = _csrf(op)
        assert (await op.post(f"{url}/pause", headers=h)).status_code == 200
        assert (await op.post(f"{url}/resume", headers=h)).status_code == 200
        assert (await op.delete(url, headers=h)).status_code == 403
    finally:
        await op.aclose()
    rows = await _audit_rows("SCHEDULE_PAUSED", sched["id"])
    assert rows[0].user_id is not None


@pytest.mark.asyncio
async def test_paused_schedule_is_not_in_the_scheduler_due_set(world: World) -> None:
    """Contract with apps/scheduler: it claims `enabled AND next_run_at <= now`."""
    sched = await world.new_schedule()
    await world.client.post(f"/api/v1/schedules/{sched['id']}/pause", headers=_csrf(world.client))

    async with AsyncSessionLocal() as db:
        row = await db.get(Schedule, uuid.UUID(sched["id"]))
        assert row is not None
        assert row.enabled is False
        assert row.next_run_at is None


@pytest.mark.asyncio
async def test_api_update_does_not_clobber_scheduler_progress(world: World) -> None:
    """A PATCH that changes only misfire settings must not rewrite the
    next_run_at / last_run_at the scheduler advanced in the meantime."""

    sched = await world.new_schedule()
    advanced = datetime(2040, 1, 1, tzinfo=UTC)
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(Schedule)
            .where(Schedule.id == uuid.UUID(sched["id"]))
            .values(next_run_at=advanced, last_run_at=advanced)
        )
        await db.commit()
    r = await world.client.patch(
        f"/api/v1/schedules/{sched['id']}",
        json={"misfire_grace_seconds": 120},
        headers=_csrf(world.client),
    )
    assert r.status_code == 200, r.text
    assert datetime.fromisoformat(r.json()["next_run_at"]) == advanced
    assert datetime.fromisoformat(r.json()["last_run_at"]) == advanced


# --- delete ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_removes_schedule_audits_and_keeps_job_history(
    world: World, sender: RecordingSender
) -> None:
    sched = await world.new_schedule()
    sid = uuid.UUID(sched["id"])

    # A job "created by" this schedule: a manual run re-pointed at it.
    h = _csrf(world.client)
    r = await world.client.post(
        f"/api/v1/scrapers/{world.scraper_id}/targets",
        json={"url": "https://example.com/x"},
        headers=h,
    )
    assert r.status_code == 201, r.text
    r = await world.client.post(f"/api/v1/scrapers/{world.scraper_id}/execute", headers=h)
    assert r.status_code == 202, r.text
    job_id = uuid.UUID(r.json()["id"])
    async with AsyncSessionLocal() as db:
        await db.execute(update(Job).where(Job.id == job_id).values(schedule_id=sid))
        await db.commit()

    r = await world.client.delete(f"/api/v1/schedules/{sched['id']}", headers=h)
    assert r.status_code == 204, r.text
    assert (await world.client.get(f"/api/v1/schedules/{sched['id']}")).status_code == 404

    async with AsyncSessionLocal() as db:
        job = await db.get(Job, job_id)
        assert job is not None  # history survives
        assert job.schedule_id is None  # lineage detached (ON DELETE SET NULL)
    rows = await _audit_rows("SCHEDULE_DELETED", sched["id"])
    assert len(rows) == 1
    assert rows[0].user_id is not None
    assert rows[0].metadata_ == {
        "scraper_id": world.scraper_id,
        "cron_expression": CRON,
        "timezone": "Asia/Jakarta",
    }


@pytest.mark.asyncio
async def test_delete_requires_csrf(world: World) -> None:
    sched = await world.new_schedule()
    r = await world.client.delete(f"/api/v1/schedules/{sched['id']}")
    assert r.status_code == 403
    assert (await world.client.get(f"/api/v1/schedules/{sched['id']}")).status_code == 200
