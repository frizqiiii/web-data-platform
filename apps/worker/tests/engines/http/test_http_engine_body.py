"""Phase 7 stage 3 (ADR-016 D1): the HTTP engine retains the response body
in memory only when the scraper has extraction rules, and only for 2xx.

Same approach as test_http_engine_security.py: httpx.MockTransport under a
real SSRF policy with a fake resolver.
"""

from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from worker.core.errors import ErrorCategory
from worker.core.execution import ExecutionContext
from worker.engines.http import engine as engine_module
from worker.engines.http.engine import EXTRACTION_MAX_BODY_BYTES, HttpEngineAdapter

from packages.pipeline.parse import Limits

HOST = "shop.example.test"
EXTRACTION = {"dataset_id": str(uuid4()), "parser": "html"}


class _Resolver:
    def resolve(self, hostname: str) -> list[str]:
        return ["93.184.216.34"]


def _context(configuration: dict | None) -> ExecutionContext:
    return ExecutionContext(
        execution_id=uuid4(),
        organization_id=uuid4(),
        project_id=uuid4(),
        scraper_id=uuid4(),
        target_id=uuid4(),
        scraper_version=1,
        engine="HTTP",
        configuration=configuration or {},
        url=f"http://{HOST}/",
        requested_at=datetime.now(UTC),
        timeout_seconds=30,
    )


def _adapter(status: int = 200, content: bytes = b"<p>hi</p>") -> HttpEngineAdapter:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"content-type": "text/html"}, content=content)

    return HttpEngineAdapter(resolver=_Resolver(), transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_body_is_not_retained_without_extraction() -> None:
    result = await _adapter().execute(_context({}))
    assert result.success is True
    assert result.body is None
    assert result.response_size_bytes == len(b"<p>hi</p>")


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [None, {}])
async def test_empty_extraction_counts_as_not_configured(empty: dict | None) -> None:
    result = await _adapter().execute(_context({"extraction": empty}))
    assert result.body is None


@pytest.mark.asyncio
async def test_body_is_returned_when_extraction_is_configured() -> None:
    result = await _adapter().execute(_context({"extraction": EXTRACTION}))
    assert result.success is True
    assert result.body == b"<p>hi</p>"
    assert result.response_size_bytes == len(b"<p>hi</p>")
    assert result.content_type == "text/html"


@pytest.mark.asyncio
async def test_body_never_appears_in_repr() -> None:
    result = await _adapter(content=b"SECRET-PAYLOAD").execute(_context({"extraction": EXTRACTION}))
    assert result.body == b"SECRET-PAYLOAD"
    assert "SECRET" not in repr(result)
    assert "SECRET" not in str(result)


@pytest.mark.asyncio
async def test_non_2xx_never_retains_a_body() -> None:
    result = await _adapter(status=503, content=b"oops").execute(
        _context({"extraction": EXTRACTION})
    )
    assert result.success is False
    assert result.body is None
    assert result.error is not None and result.error.category == ErrorCategory.HTTP_ERROR


@pytest.mark.asyncio
async def test_empty_2xx_body_is_empty_bytes_not_none() -> None:
    result = await _adapter(content=b"").execute(_context({"extraction": EXTRACTION}))
    assert result.success is True
    assert result.body == b""


@pytest.mark.asyncio
async def test_retained_body_is_capped_below_max_response_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(engine_module, "EXTRACTION_MAX_BODY_BYTES", 50)
    adapter = _adapter(content=b"x" * 51)
    cfg = {"extraction": EXTRACTION, "max_response_bytes": 10_000}
    result = await adapter.execute(_context(cfg))
    assert result.success is False
    assert result.error is not None
    assert result.error.category == ErrorCategory.RESPONSE_TOO_LARGE
    assert result.error.retryable is False
    assert result.body is None


@pytest.mark.asyncio
async def test_same_size_is_fine_without_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine_module, "EXTRACTION_MAX_BODY_BYTES", 50)
    result = await _adapter(content=b"x" * 51).execute(_context({"max_response_bytes": 10_000}))
    assert result.success is True and result.body is None


@pytest.mark.asyncio
async def test_configured_max_response_bytes_still_wins_when_smaller() -> None:
    cfg = {"extraction": EXTRACTION, "max_response_bytes": 10}
    result = await _adapter(content=b"x" * 11).execute(_context(cfg))
    assert result.success is False
    assert result.error is not None
    assert result.error.category == ErrorCategory.RESPONSE_TOO_LARGE


def test_extraction_body_cap_matches_the_pipeline_parse_cap() -> None:
    # If these drift, the engine would buffer bodies the parser refuses (or
    # refuse bodies the parser accepts).
    assert Limits().max_parse_bytes == EXTRACTION_MAX_BODY_BYTES
