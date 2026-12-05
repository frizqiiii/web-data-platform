"""Unit tests for engine-specific scraper configuration validation
(ADR-005) — pure Pydantic validation, no database needed."""

import pytest
from app.models.scraper import ScraperEngine
from app.schemas.scraper_configuration import (
    MAX_EXTRACTION_JSON_CHARS,
    BrowserEngineConfig,
    HttpEngineConfig,
    ScraperConfiguration,
    default_configuration_for_engine,
    dump_configuration,
)
from pydantic import TypeAdapter, ValidationError

_adapter: TypeAdapter = TypeAdapter(ScraperConfiguration)


def test_http_config_applies_sane_defaults() -> None:
    config = HttpEngineConfig()
    assert config.timeout_seconds == 30
    assert config.concurrency == 1
    assert config.headers == {}


def test_http_config_rejects_unknown_fields() -> None:
    """extra="forbid" — untrusted external input must not silently
    accept fields we don't recognize."""
    with pytest.raises(ValidationError):
        HttpEngineConfig(this_field_does_not_exist="oops")  # type: ignore[call-arg]


def test_http_config_rejects_timeout_out_of_range() -> None:
    with pytest.raises(ValidationError):
        HttpEngineConfig(timeout_seconds=0)
    with pytest.raises(ValidationError):
        HttpEngineConfig(timeout_seconds=10_000)


def test_http_config_rejects_excessive_concurrency() -> None:
    with pytest.raises(ValidationError):
        HttpEngineConfig(concurrency=1000)


def test_browser_config_rejects_invalid_wait_until() -> None:
    with pytest.raises(ValidationError):
        BrowserEngineConfig(wait_until="not-a-real-option")  # type: ignore[arg-type]


def test_discriminated_union_picks_correct_schema_by_engine_field() -> None:
    parsed = _adapter.validate_python({"engine": "HTTP", "timeout_seconds": 45})
    assert isinstance(parsed, HttpEngineConfig)
    assert parsed.timeout_seconds == 45

    parsed_browser = _adapter.validate_python({"engine": "BROWSER", "viewport_width": 1920})
    assert isinstance(parsed_browser, BrowserEngineConfig)
    assert parsed_browser.viewport_width == 1920


def test_discriminated_union_rejects_unknown_engine() -> None:
    with pytest.raises(ValidationError):
        _adapter.validate_python({"engine": "NOT_A_REAL_ENGINE"})


def test_default_configuration_for_engine_matches_schema_defaults() -> None:
    defaults = default_configuration_for_engine(ScraperEngine.HTTP.value)
    assert defaults["timeout_seconds"] == 30
    assert defaults["engine"] == "HTTP"


# --- Phase 7: optional extraction rules (ADR-016) ---------------------------

_EXTRACTION = {
    "dataset_id": "00000000-0000-0000-0000-000000000001",
    "parser": "html",
    "record_selector": "div.p",
    "fields": {"sku": {"selector": ".sku"}},
}


def test_extraction_is_optional_and_absent_from_stored_defaults() -> None:
    assert HttpEngineConfig().extraction is None
    assert "extraction" not in default_configuration_for_engine(ScraperEngine.HTTP.value)
    assert "extraction" not in dump_configuration(HttpEngineConfig())


def test_extraction_is_kept_when_set() -> None:
    dumped = dump_configuration(HttpEngineConfig(extraction=_EXTRACTION))
    assert dumped["extraction"] == _EXTRACTION


def test_extraction_is_http_only() -> None:
    with pytest.raises(ValidationError):
        _adapter.validate_python({"engine": "BROWSER", "extraction": _EXTRACTION})
    with pytest.raises(ValidationError):
        _adapter.validate_python({"engine": "SCRAPY", "extraction": _EXTRACTION})
    parsed = _adapter.validate_python({"engine": "HTTP", "extraction": _EXTRACTION})
    assert isinstance(parsed, HttpEngineConfig) and parsed.extraction == _EXTRACTION


def test_extraction_must_be_an_object_and_bounded() -> None:
    with pytest.raises(ValidationError):
        HttpEngineConfig(extraction="nope")  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        HttpEngineConfig(extraction={"fields": {"a": "x" * MAX_EXTRACTION_JSON_CHARS}})
