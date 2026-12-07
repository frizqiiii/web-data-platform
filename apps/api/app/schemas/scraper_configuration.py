"""Engine-specific scraper configuration schemas (ADR-005).

`configuration` is stored as JSONB precisely so new engines can be
added without a migration — but that only works if every write is
validated against a strict, engine-specific schema first. This module
is that validation boundary. `extra="forbid"` on every config here is
deliberate and different from Phase 1's Settings classes: this is
untrusted external input (an API caller's JSON body), not an internal
shared .env — unknown fields here should be rejected, not ignored.

Adding a 4th engine later means adding one more class + one more
branch in `parse_configuration` — it does NOT touch Scraper, the
migration, or any existing engine's schema (this is what Section 6's
"Domain -> Scraper Definition -> Execution Command -> Engine Adapter"
separation is for).
"""

import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator

from app.models.scraper import ScraperEngine

MAX_EXTRACTION_JSON_CHARS = 64_000
# Platform hard cap on raw-document retention (ADR-018 D4). The worker clamps
# to its own `raw_max_retention_days` setting; no scraper can exceed this.
MAX_RAW_RETENTION_DAYS = 365


class RawStorageConfig(BaseModel):
    """Phase 8 (ADR-018 D4): whether and how long the raw fetched document
    is kept in object storage. `off` (the default) keeps nothing."""

    model_config = {"extra": "forbid"}

    retain: Literal["off", "on_failure", "always"] = "off"
    # None = the platform default (worker setting `raw_default_retention_days`).
    # strict: "30" or true must not be coerced into a retention period.
    retention_days: int | None = Field(default=None, ge=1, le=MAX_RAW_RETENTION_DAYS, strict=True)


class HttpEngineConfig(BaseModel):
    model_config = {"extra": "forbid"}

    engine: Literal[ScraperEngine.HTTP] = ScraperEngine.HTTP
    timeout_seconds: int = Field(default=30, ge=1, le=300)
    max_redirects: int = Field(default=5, ge=0, le=10)
    concurrency: int = Field(default=1, ge=1, le=50)
    rate_limit_per_minute: int | None = Field(default=None, ge=1, le=10_000)
    user_agent: str | None = Field(default=None, max_length=255)
    headers: dict[str, str] = Field(default_factory=dict)
    # Phase 3 (Section 19): the HTTP engine's streaming response-size
    # cap. Additive, backward-compatible field — existing stored
    # configurations without it get the same 20_000_000 default the
    # engine itself falls back to when the key is absent, so this is
    # not a breaking schema change for already-created scrapers.
    max_response_bytes: int = Field(default=20_000_000, ge=1, le=200_000_000)
    # Phase 7 (ADR-016): optional extraction rules. Additive, so stored
    # configurations without it stay valid. Only the SHAPE/size is checked
    # here; the deep check (selectors, field names against the dataset's
    # schema, dataset ownership) needs the database and lives in
    # app/services/extraction_config_service.py.
    extraction: dict[str, Any] | None = None
    # Phase 8 (ADR-018): raw document capture policy. Additive; absent = off.
    storage: RawStorageConfig | None = None

    @field_validator("extraction")
    @classmethod
    def _bounded_extraction(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is not None and len(json.dumps(value, default=str)) > MAX_EXTRACTION_JSON_CHARS:
            raise ValueError("extraction config is too large")
        return value


class BrowserEngineConfig(BaseModel):
    model_config = {"extra": "forbid"}

    engine: Literal[ScraperEngine.BROWSER] = ScraperEngine.BROWSER
    timeout_seconds: int = Field(default=60, ge=1, le=300)
    concurrency: int = Field(default=1, ge=1, le=10)
    user_agent: str | None = Field(default=None, max_length=255)
    viewport_width: int = Field(default=1280, ge=320, le=3840)
    viewport_height: int = Field(default=720, ge=240, le=2160)
    wait_until: Literal["load", "domcontentloaded", "networkidle"] = "load"


class ScrapyEngineConfig(BaseModel):
    model_config = {"extra": "forbid"}

    engine: Literal[ScraperEngine.SCRAPY] = ScraperEngine.SCRAPY
    timeout_seconds: int = Field(default=30, ge=1, le=300)
    concurrency: int = Field(default=1, ge=1, le=50)
    obey_robots_txt: bool = True


ScraperConfiguration = Annotated[
    HttpEngineConfig | BrowserEngineConfig | ScrapyEngineConfig,
    Field(discriminator="engine"),
]


def default_configuration_for_engine(engine: str) -> dict:
    """Used when a scraper is created without an explicit
    `configuration` body — returns the engine's defaults as a plain
    dict, ready to store in the JSONB column."""
    defaults: dict[str, type[BaseModel]] = {
        ScraperEngine.HTTP.value: HttpEngineConfig,
        ScraperEngine.BROWSER.value: BrowserEngineConfig,
        ScraperEngine.SCRAPY.value: ScrapyEngineConfig,
    }
    return dump_configuration(defaults[engine]())


def dump_configuration(config: BaseModel) -> dict:
    """The one place a validated configuration becomes a stored dict.

    `extraction` and `storage` are omitted when unset so existing/default configurations
    keep exactly the shape they had before Phase 7."""
    data = config.model_dump(mode="json")
    if data.get("extraction") is None:
        data.pop("extraction", None)
    if data.get("storage") is None:
        data.pop("storage", None)
    return data
