"""Phase 8 (ADR-018 D4): when the HTTP engine keeps the body for raw capture.

Same approach as test_http_engine_body.py (MockTransport + fake resolver).
The engine only decides what to keep; whether to capture is the worker's job.
"""

from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from worker.core.errors import ErrorCategory
from worker.core.execution import ExecutionContext
from worker.engines.http import engine as engine_module
from worker.engines.http.engine import HttpEngineAdapter

HOST = "shop.example.test"
EXTRACTION = {"dataset_id": str(uuid4()), "parser": "html"}


class _Resolver:
    def resolve(self, hostname: str) -> list[str]:
        return ["93.184.216.34"]


def _context(configuration: dict) -> ExecutionContext:
    return ExecutionContext(
        execution_id=uuid4(),
        organization_id=uuid4(),
        project_id=uuid4(),
        scraper_id=uuid4(),
        target_id=uuid4(),
        scraper_version=1,
        engine="HTTP",
        configuration=configuration,
        url=f"http://{HOST}/",
        requested_at=datetime.now(UTC),
        timeout_seconds=30,
    )


def _adapter(status: int = 200, content: bytes = b"<p>hi</p>") -> HttpEngineAdapter:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"content-type": "text/html"}, content=content)

    return HttpEngineAdapter(resolver=_Resolver(), transport=httpx.MockTransport(handler))


def _storage(retain: str) -> dict:
    return {"storage": {"retain": retain}}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 404, 503])
async def test_off_never_keeps_a_body(status: int) -> None:
    result = await _adapter(status).execute(_context(_storage("off")))
    assert result.body is None


@pytest.mark.asyncio
async def test_always_keeps_a_successful_body_without_extraction() -> None:
    result = await _adapter().execute(_context(_storage("always")))
    assert result.success is True
    assert result.body == b"<p>hi</p>"


@pytest.mark.asyncio
@pytest.mark.parametrize("retain", ["always", "on_failure"])
@pytest.mark.parametrize("status", [404, 503])
async def test_a_failing_response_keeps_its_body_when_capture_is_on(
    retain: str, status: int
) -> None:
    result = await _adapter(status, b"error page").execute(_context(_storage(retain)))
    assert result.success is False
    assert result.error is not None and result.error.category == ErrorCategory.HTTP_ERROR
    assert result.body == b"error page"


@pytest.mark.asyncio
async def test_on_failure_does_not_keep_a_successful_body_without_extraction() -> None:
    result = await _adapter().execute(_context(_storage("on_failure")))
    assert result.success is True and result.body is None


@pytest.mark.asyncio
async def test_on_failure_keeps_a_successful_body_when_extraction_could_still_fail() -> None:
    result = await _adapter().execute(
        _context({**_storage("on_failure"), "extraction": EXTRACTION})
    )
    assert result.body == b"<p>hi</p>"


@pytest.mark.asyncio
async def test_capture_without_extraction_never_fails_a_run_for_a_big_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine_module, "EXTRACTION_MAX_BODY_BYTES", 50)
    cfg = {**_storage("always"), "max_response_bytes": 10_000}
    result = await _adapter(content=b"x" * 51).execute(_context(cfg))
    assert result.success is True
    assert result.body is None  # not kept (over the capture cap), run unaffected
    assert result.response_size_bytes == 51


@pytest.mark.asyncio
async def test_a_big_failing_body_is_not_kept_and_keeps_its_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine_module, "EXTRACTION_MAX_BODY_BYTES", 50)
    cfg = {**_storage("on_failure"), "max_response_bytes": 10_000}
    result = await _adapter(503, b"x" * 51).execute(_context(cfg))
    assert result.error is not None and result.error.category == ErrorCategory.HTTP_ERROR
    assert result.body is None


@pytest.mark.asyncio
async def test_the_hard_response_limit_still_applies_with_capture_on() -> None:
    cfg = {**_storage("always"), "max_response_bytes": 10}
    result = await _adapter(content=b"x" * 11).execute(_context(cfg))
    assert result.success is False
    assert result.error is not None
    assert result.error.category == ErrorCategory.RESPONSE_TOO_LARGE


@pytest.mark.asyncio
async def test_extraction_keeps_its_strict_cap_even_with_capture_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine_module, "EXTRACTION_MAX_BODY_BYTES", 50)
    cfg = {**_storage("always"), "extraction": EXTRACTION, "max_response_bytes": 10_000}
    result = await _adapter(content=b"x" * 51).execute(_context(cfg))
    assert result.success is False
    assert result.error is not None
    assert result.error.category == ErrorCategory.RESPONSE_TOO_LARGE


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["nonsense", None, 5, ["always"]])
async def test_a_malformed_storage_value_is_treated_as_off(bad: object) -> None:
    result = await _adapter().execute(_context({"storage": bad}))
    assert result.success is True and result.body is None
