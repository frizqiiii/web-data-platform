"""The extraction stage (Phase 7 stage 4, ADR-016).

Runs after a successful fetch whose scraper has `configuration["extraction"]`.
It does everything that can be done OUTSIDE the finishing transaction:
load the dataset (tenant + project scoped), re-validate the stored rules
against the dataset's CURRENT schema, and run the pure pipeline over the
in-memory body. It either returns a `PreparedExtraction` for
`store_extraction`, or a FAILED `ExecutionResult` that keeps the fetch
metadata and drops the body. Nothing is written here.

Failure mapping (all non-retryable unless noted: re-running the same fetch
would produce the same outcome):

  dataset missing / foreign, rules no longer valid  VALIDATION_ERROR
  document unusable (no records, malformed, caps)   PARSER_FAILURE
  body not retained (an engine bug)                 INTERNAL_ERROR
"""

import asyncio
import uuid
from dataclasses import replace

from sqlalchemy.ext.asyncio import AsyncEngine

from packages.pipeline.errors import ConfigError, ParseError
from packages.pipeline.extraction import parse_extraction_config
from packages.pipeline.parse import encoding_from_content_type
from packages.pipeline.process import process_document
from packages.pipeline.schema import parse_schema_definition
from worker.core.errors import ErrorCategory
from worker.core.execution import ExecutionContext, ExecutionError, ExecutionResult
from worker.db.extraction import PreparedExtraction, load_dataset


def wants_extraction(context: ExecutionContext) -> bool:
    return bool((context.configuration or {}).get("extraction"))


def _fail(
    result: ExecutionResult, category: ErrorCategory, message: str, *, retryable: bool = False
) -> ExecutionResult:
    return replace(
        result,
        success=False,
        body=None,
        error=ExecutionError(category=category, message=message, retryable=retryable),
    )


async def prepare_extraction(
    engine: AsyncEngine, context: ExecutionContext, result: ExecutionResult
) -> PreparedExtraction | ExecutionResult:
    raw = (context.configuration or {}).get("extraction")
    try:
        dataset_id = uuid.UUID(str((raw or {}).get("dataset_id")))
    except (ValueError, AttributeError):
        return _fail(result, ErrorCategory.VALIDATION_ERROR, "extraction dataset id is invalid")

    async with engine.connect() as conn:
        dataset = await load_dataset(
            conn,
            dataset_id=dataset_id,
            organization_id=context.organization_id,
            project_id=context.project_id,
        )
    if dataset is None:
        return _fail(result, ErrorCategory.VALIDATION_ERROR, "extraction dataset was not found")

    try:
        schema = parse_schema_definition(dataset.schema_definition)
        config = parse_extraction_config(raw, schema_fields=frozenset(schema.fields))
    except ConfigError:
        return _fail(
            result,
            ErrorCategory.VALIDATION_ERROR,
            "extraction configuration is no longer valid for the dataset schema",
        )

    body = result.body
    if body is None:
        return _fail(
            result, ErrorCategory.INTERNAL_ERROR, "response body was not retained for extraction"
        )

    try:
        batch = await asyncio.to_thread(
            process_document,
            body,
            config,
            schema,
            base_url=result.final_url,
            encoding=encoding_from_content_type(result.content_type),
        )
    except ParseError as exc:
        # The code is a fixed token (never document content).
        return _fail(
            result, ErrorCategory.PARSER_FAILURE, f"document could not be processed: {exc.code}"
        )

    return PreparedExtraction(
        dataset_id=dataset.id,
        schema_version=dataset.schema_version,
        batch=batch,
        scraper_id=context.scraper_id,
        target_id=context.target_id,
        scraper_version=context.scraper_version,
        source_url=result.final_url,
    )
