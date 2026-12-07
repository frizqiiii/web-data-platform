"""Dataset business logic (Phase 7 stage 5, ADR-016).

RULES
- `organization_id` / `project_id` are copied from the caller-verified
  project (ADR-004); every query below filters by `organization_id`.
- A definition is valid iff `packages.pipeline.schema.parse_schema_definition`
  accepts it, the same function the worker runs.
- `schema_version` is bumped here, exactly when the stored definition
  changes. Existing records keep the version they were validated against.
- Mutations lock the dataset row (`FOR UPDATE`). The worker holds `FOR SHARE`
  on that row while it stores records, so a schema change and a record write
  are serialized: either the worker's records land first and are visible to
  the checks below, or the change lands first and the worker fails the
  attempt as retryable (`DatasetChanged`).
- Changes that would silently orphan data are refused (409):
    * changing `key_fields` once records exist (every old record would stop
      matching and be re-created as version 1 under a new key);
    * a schema that makes a scraper's stored extraction rules invalid.
  Deleting is refused while records exist or a scraper still references the
  dataset. (Retention of old datasets is a Phase 8 concern.)
"""

import uuid
from typing import Any

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.dataset import Dataset
from app.models.extracted_record import ExtractedRecord
from app.models.record_validation_failure import RecordValidationFailure
from app.models.run_extraction import RunExtraction
from app.models.scraper import Scraper
from packages.pipeline.errors import ConfigError, FieldError
from packages.pipeline.extraction import parse_extraction_config
from packages.pipeline.schema import DatasetSchema, parse_schema_definition

MAX_DATASETS_PER_PROJECT = 100


class DatasetServiceError(Exception):
    pass


class SlugAlreadyTaken(DatasetServiceError):
    pass


class DatasetLimitReached(DatasetServiceError):
    pass


class InvalidSchemaDefinition(DatasetServiceError):
    def __init__(self, issues: list[FieldError]) -> None:
        super().__init__("invalid schema definition")
        self.issues = issues

    def as_detail(self) -> list[dict[str, str]]:
        return [i.as_dict() for i in self.issues]


class SchemaBreaksScrapers(DatasetServiceError):
    def __init__(self, scraper_ids: list[uuid.UUID]) -> None:
        super().__init__("schema change would invalidate scraper extraction rules")
        self.scraper_ids = scraper_ids


class KeyFieldsLocked(DatasetServiceError):
    pass


class DatasetInUse(DatasetServiceError):
    def __init__(self, *, has_records: bool, scraper_ids: list[uuid.UUID]) -> None:
        super().__init__("dataset is in use")
        self.has_records = has_records
        self.scraper_ids = scraper_ids


def parse_definition(definition: dict[str, Any]) -> DatasetSchema:
    try:
        return parse_schema_definition(definition)
    except ConfigError as exc:
        raise InvalidSchemaDefinition(exc.issues) from None


async def create_dataset(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    project_id: uuid.UUID,
    created_by: uuid.UUID,
    name: str,
    slug: str,
    description: str | None,
    schema_definition: dict[str, Any],
) -> Dataset:
    parse_definition(schema_definition)
    if await db.scalar(
        select(Dataset.id).where(Dataset.project_id == project_id, Dataset.slug == slug)
    ):
        raise SlugAlreadyTaken(slug)
    total = await db.scalar(
        select(func.count()).select_from(Dataset).where(Dataset.project_id == project_id)
    )
    if (total or 0) >= MAX_DATASETS_PER_PROJECT:
        raise DatasetLimitReached
    dataset = Dataset(
        id=uuid.uuid4(),
        organization_id=organization_id,
        project_id=project_id,
        name=name,
        slug=slug,
        description=description,
        schema_definition=schema_definition,
        schema_version=1,
        created_by=created_by,
    )
    db.add(dataset)
    await db.flush()
    return dataset


async def list_datasets(
    db: AsyncSession, *, organization_id: uuid.UUID, project_id: uuid.UUID, limit: int, offset: int
) -> list[Dataset]:
    rows = await db.scalars(
        select(Dataset)
        .where(Dataset.organization_id == organization_id, Dataset.project_id == project_id)
        .order_by(Dataset.created_at.desc(), Dataset.id)
        .limit(limit)
        .offset(offset)
    )
    return list(rows)


async def scrapers_referencing(
    db: AsyncSession, *, project_id: uuid.UUID, dataset_id: uuid.UUID
) -> list[Scraper]:
    rows = await db.scalars(
        select(Scraper)
        .where(
            Scraper.project_id == project_id,
            Scraper.configuration["extraction"]["dataset_id"].astext == str(dataset_id),
        )
        .order_by(Scraper.created_at, Scraper.id)
    )
    return list(rows)


async def has_records(db: AsyncSession, dataset: Dataset) -> bool:
    return bool(
        await db.scalar(
            select(
                exists().where(
                    ExtractedRecord.dataset_id == dataset.id,
                    ExtractedRecord.organization_id == dataset.organization_id,
                )
            )
        )
    )


async def lock_dataset(db: AsyncSession, dataset: Dataset) -> None:
    """Re-read the row under `FOR UPDATE` so concurrent PATCHes serialize and
    the checks below see what the worker has committed."""
    await db.refresh(dataset, with_for_update=True)


class _Unset:
    """Marker type: the caller did not mention the field."""


UNSET = _Unset()


async def apply_update(
    db: AsyncSession,
    dataset: Dataset,
    *,
    name: str | None,
    description: str | None,
    schema_definition: dict[str, Any] | None,
    version_keep_last: int | None | _Unset = UNSET,
    version_max_age_days: int | None | _Unset = UNSET,
) -> list[str]:
    """Returns the names of the fields that actually changed ([] = no-op).

    For the two retention fields UNSET = leave alone, None = keep all versions."""
    await lock_dataset(db, dataset)
    changed: list[str] = []
    if not isinstance(version_keep_last, _Unset) and version_keep_last != dataset.version_keep_last:
        dataset.version_keep_last = version_keep_last
        changed.append("version_keep_last")
    if (
        not isinstance(version_max_age_days, _Unset)
        and version_max_age_days != dataset.version_max_age_days
    ):
        dataset.version_max_age_days = version_max_age_days
        changed.append("version_max_age_days")
    if name is not None and name != dataset.name:
        dataset.name = name
        changed.append("name")
    if description is not None and description != dataset.description:
        dataset.description = description
        changed.append("description")
    if schema_definition is not None and schema_definition != dataset.schema_definition:
        new_schema = parse_definition(schema_definition)
        old_schema = parse_definition(dataset.schema_definition)
        if new_schema.key_fields != old_schema.key_fields and await has_records(db, dataset):
            raise KeyFieldsLocked
        broken = await _scrapers_broken_by(db, dataset, new_schema)
        if broken:
            raise SchemaBreaksScrapers(broken)
        dataset.schema_definition = schema_definition
        dataset.schema_version = dataset.schema_version + 1
        changed.append("schema_definition")
    if changed:
        await db.flush()
        await db.refresh(dataset)
    return changed


async def _scrapers_broken_by(
    db: AsyncSession, dataset: Dataset, new_schema: DatasetSchema
) -> list[uuid.UUID]:
    fields = frozenset(new_schema.fields)
    broken: list[uuid.UUID] = []
    for scraper in await scrapers_referencing(
        db, project_id=dataset.project_id, dataset_id=dataset.id
    ):
        try:
            parse_extraction_config(scraper.configuration.get("extraction"), schema_fields=fields)
        except ConfigError:
            broken.append(scraper.id)
    return broken


async def check_deletable(db: AsyncSession, dataset: Dataset) -> None:
    await lock_dataset(db, dataset)
    records = await has_records(db, dataset)
    scrapers = await scrapers_referencing(db, project_id=dataset.project_id, dataset_id=dataset.id)
    if records or scrapers:
        raise DatasetInUse(has_records=records, scraper_ids=[s.id for s in scrapers])


# --- reads -------------------------------------------------------------------


async def list_records(
    db: AsyncSession,
    dataset: Dataset,
    *,
    key: str | None,
    all_versions: bool,
    limit: int,
    offset: int,
) -> list[ExtractedRecord]:
    stmt = select(ExtractedRecord).where(
        ExtractedRecord.dataset_id == dataset.id,
        ExtractedRecord.organization_id == dataset.organization_id,
    )
    if key is not None:
        stmt = stmt.where(ExtractedRecord.record_key == key)
    if all_versions:
        stmt = stmt.order_by(ExtractedRecord.record_key, ExtractedRecord.version.desc())
    else:
        # latest version per key: DISTINCT ON takes the first row per key
        # under this ordering; LIMIT/OFFSET then apply to the distinct rows.
        stmt = stmt.distinct(ExtractedRecord.record_key).order_by(
            ExtractedRecord.record_key, ExtractedRecord.version.desc()
        )
    rows = await db.scalars(stmt.limit(limit).offset(offset))
    return list(rows)


async def get_run_extraction(
    db: AsyncSession, *, organization_id: uuid.UUID, run_id: uuid.UUID
) -> RunExtraction | None:
    rows = await db.scalars(
        select(RunExtraction).where(
            RunExtraction.scrape_run_id == run_id,
            RunExtraction.organization_id == organization_id,
        )
    )
    return rows.first()


async def list_failures(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    run_id: uuid.UUID,
    limit: int,
    offset: int,
) -> list[RecordValidationFailure]:
    rows = await db.scalars(
        select(RecordValidationFailure)
        .where(
            RecordValidationFailure.scrape_run_id == run_id,
            RecordValidationFailure.organization_id == organization_id,
        )
        .order_by(RecordValidationFailure.record_index)
        .limit(limit)
        .offset(offset)
    )
    return list(rows)
