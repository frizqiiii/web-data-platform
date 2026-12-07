"""Dataset request/response schemas (Phase 7 stage 5, ADR-016).

`schema_definition` is only shape/size checked here; the real validation is
`packages.pipeline.schema.parse_schema_definition`, applied by the service
layer, so the API and the worker interpret a definition identically.

`organization_id` / `project_id` are never accepted from the client
(ADR-004); pydantic ignores unknown body keys, and the service copies the
tenant ids from the caller-verified project.
"""

import json
from datetime import datetime
from typing import Any, Self

from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.project import SLUG_PATTERN

MAX_SCHEMA_JSON_CHARS = 64_000
MAX_VERSION_LIMIT = 1_000_000


def _bounded(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if value is not None and len(json.dumps(value, default=str)) > MAX_SCHEMA_JSON_CHARS:
        raise ValueError("schema_definition is too large")
    return value


class DatasetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    slug: str = Field(min_length=1, max_length=100, pattern=SLUG_PATTERN)
    description: str | None = Field(default=None, max_length=10_000)
    schema_definition: dict[str, Any]

    @field_validator("name")
    @classmethod
    def _reject_blank_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("name cannot be blank")
        return value

    _check_size = field_validator("schema_definition")(_bounded)


class DatasetUpdate(BaseModel):
    """`slug` is immutable. Changing `schema_definition` bumps
    `schema_version` (service layer)."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=10_000)
    schema_definition: dict[str, Any] | None = None
    # Record-version retention (ADR-018 D6). Omitted = unchanged; null = keep
    # all versions; a number >= 1 = the limit. strict: "30" / true are rejected.
    version_keep_last: int | None = Field(default=None, ge=1, le=MAX_VERSION_LIMIT, strict=True)
    version_max_age_days: int | None = Field(default=None, ge=1, le=MAX_VERSION_LIMIT, strict=True)

    @field_validator("name")
    @classmethod
    def _reject_blank_name(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("name cannot be blank")
        return value

    _check_size = field_validator("schema_definition")(_bounded)

    @model_validator(mode="after")
    def _require_a_change(self) -> Self:
        if not self.model_fields_set & {
            "name",
            "description",
            "schema_definition",
            "version_keep_last",
            "version_max_age_days",
        }:
            raise ValueError("at least one field must be provided")
        return self


class DatasetResponse(BaseModel):
    id: str
    organization_id: str
    project_id: str
    name: str
    slug: str
    description: str | None
    schema_definition: dict[str, Any]
    schema_version: int
    version_keep_last: int | None
    version_max_age_days: int | None
    created_at: datetime
    updated_at: datetime


class RecordResponse(BaseModel):
    id: str
    record_key: str
    version: int
    data: dict[str, Any]
    content_hash: str
    schema_version: int
    scraper_version: int
    scrape_run_id: str | None
    scraper_id: str | None
    target_id: str | None
    source_url: str | None
    source_content_hash: str | None
    extracted_at: datetime


class RunExtractionResponse(BaseModel):
    scrape_run_id: str
    dataset_id: str
    schema_version: int
    records_found: int
    records_invalid: int
    records_duplicate: int
    records_unchanged: int
    records_created: int
    records_updated: int
    failures_truncated: bool
    source_content_hash: str
    source_content_length: int
    created_at: datetime


class ValidationFailureResponse(BaseModel):
    id: str
    dataset_id: str
    scrape_run_id: str
    schema_version: int
    record_index: int
    errors: list[dict[str, Any]]
    created_at: datetime
