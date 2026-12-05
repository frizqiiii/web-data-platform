"""Deep validation of `Scraper.configuration["extraction"]` (ADR-016).

The pydantic schema only checks shape and size. This checks what needs the
database: the referenced dataset must exist IN THE SCRAPER'S OWN PROJECT
(so a scraper can never be pointed at another tenant's dataset), and the
field rules must reference fields of that dataset's schema, with valid CSS
selectors / JSON paths. The same pure functions run in the worker at run
time, so what is accepted here is what the pipeline will execute.

A dataset that is missing and one that belongs to someone else give the
same issue, so ids cannot be probed.
"""

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.dataset import Dataset
from packages.pipeline.errors import ConfigError, FieldError
from packages.pipeline.extraction import parse_extraction_config
from packages.pipeline.schema import parse_schema_definition


class ExtractionConfigInvalid(Exception):
    def __init__(self, issues: list[FieldError]) -> None:
        self.issues = issues
        super().__init__("invalid extraction configuration")

    def as_detail(self) -> list[dict[str, str]]:
        return [i.as_dict() for i in self.issues]


async def validate_extraction(
    db: AsyncSession, *, project_id: uuid.UUID, configuration: dict[str, Any]
) -> None:
    """No-op when the configuration has no extraction rules."""
    raw = configuration.get("extraction")
    if raw is None:
        return
    if not isinstance(raw, dict):
        raise ExtractionConfigInvalid([FieldError("$.extraction", "invalid_type")])
    try:
        dataset_id = uuid.UUID(str(raw.get("dataset_id")))
    except ValueError:
        raise ExtractionConfigInvalid(
            [FieldError("$.extraction.dataset_id", "invalid_value")]
        ) from None

    dataset = await db.scalar(
        select(Dataset).where(Dataset.id == dataset_id, Dataset.project_id == project_id)
    )
    if dataset is None:
        raise ExtractionConfigInvalid([FieldError("$.extraction.dataset_id", "dataset_not_found")])
    try:
        schema = parse_schema_definition(dataset.schema_definition)
    except ConfigError:
        raise ExtractionConfigInvalid(
            [FieldError("$.extraction.dataset_id", "dataset_schema_invalid")]
        ) from None
    try:
        parse_extraction_config(raw, schema_fields=frozenset(schema.fields))
    except ConfigError as exc:
        raise ExtractionConfigInvalid(exc.issues) from None
