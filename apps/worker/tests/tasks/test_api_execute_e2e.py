"""API-level end-to-end (Phase 5d, F6): `POST /scrapers/{id}/execute` with the
REAL publisher and Redis broker -> in-process Celery worker (solo pool) ->
PostgreSQL -> read back through `GET /jobs/{id}` and `GET /jobs/{id}/runs`.

Only the engine adapter is scripted (SSRF blocks loopback; no live sites,
§79). Status as authored: UNVERIFIED in the authoring sandbox. Time limits
are not covered (solo pool).

    uv run pytest apps/worker/tests/tasks/test_api_execute_e2e.py -m integration -v
"""

import asyncio
import uuid

import pytest
from app.main import app
from celery.contrib.testing.worker import start_worker
from httpx import ASGITransport, AsyncClient
from worker.core.execution import ExecutionContext, ExecutionResult
from worker.engines.base import EngineAdapter
from worker.main import app as celery_app
from worker.tasks import scrape as scrape_module

pytestmark = pytest.mark.integration

PASSWORD = "correct horse battery staple 42!"


class _Adapter:
    async def execute(self, context: ExecutionContext) -> ExecutionResult:
        return ExecutionResult(
            success=True,
            engine=context.engine,
            final_url=context.url,
            http_status=200,
            content_type="text/html",
            response_size_bytes=1,
            duration_ms=1,
            safe_response_headers={},
            error=None,
        )


class _Resolver:
    def resolve(self, engine: str) -> EngineAdapter:
        return _Adapter()


def _csrf(client: AsyncClient) -> dict[str, str]:
    token = client.cookies.get("csrf_token")
    assert token
    return {"X-CSRF-Token": token}


@pytest.mark.asyncio
async def test_execute_via_api_is_processed_by_a_real_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scrape_module, "build_engine_resolver", lambda: _Resolver())
    sfx = uuid.uuid4().hex[:12]
    email = f"e2e-{sfx}@wdp-test-mail.com"

    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as c:
        r = await c.post(
            "/api/v1/auth/register", json={"email": email, "password": PASSWORD, "name": "E"}
        )
        assert r.status_code == 201, r.text
        r = await c.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
        assert r.status_code == 200, r.text
        h = _csrf(c)
        org = (
            await c.post("/api/v1/organizations", json={"name": "O", "slug": f"o-{sfx}"}, headers=h)
        ).json()["id"]
        project = (
            await c.post(
                f"/api/v1/projects?organization_id={org}",
                json={"name": "P", "slug": f"p-{sfx}"},
                headers=h,
            )
        ).json()["id"]
        await c.patch(f"/api/v1/projects/{project}", json={"status": "ACTIVE"}, headers=h)
        scraper = (
            await c.post(
                f"/api/v1/projects/{project}/scrapers",
                json={"name": "S", "slug": f"s-{sfx}", "engine": "HTTP"},
                headers=h,
            )
        ).json()["id"]
        await c.patch(f"/api/v1/scrapers/{scraper}", json={"status": "ACTIVE"}, headers=h)
        for i in range(2):
            r = await c.post(
                f"/api/v1/scrapers/{scraper}/targets",
                json={"url": f"https://example.com/e2e/{i}"},
                headers=h,
            )
            assert r.status_code == 201, r.text

        with start_worker(celery_app, pool="solo", perform_ping_check=False, loglevel="WARNING"):
            r = await c.post(f"/api/v1/scrapers/{scraper}/execute", headers=h)
            assert r.status_code == 202, r.text
            assert r.json()["undelivered_runs"] == 0
            job_id = r.json()["id"]

            status = None
            for _ in range(60):
                status = (await c.get(f"/api/v1/jobs/{job_id}")).json()["status"]
                if status in ("SUCCEEDED", "FAILED"):
                    break
                await asyncio.sleep(0.5)

        assert status == "SUCCEEDED"
        runs = (await c.get(f"/api/v1/jobs/{job_id}/runs")).json()
        assert [x["status"] for x in runs] == ["SUCCEEDED", "SUCCEEDED"]
        assert all(x["http_status"] == 200 and x["error"] is None for x in runs)
        listed = (await c.get(f"/api/v1/jobs?organization_id={org}&status=SUCCEEDED")).json()
        assert [j["id"] for j in listed] == [job_id]
