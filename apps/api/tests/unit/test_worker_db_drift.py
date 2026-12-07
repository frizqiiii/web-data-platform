"""Drift guard: worker/db definitions vs the API's ORM models (ADR-011).

The worker must not import `app.*` in production code, so its Core
tables in `worker.db.tables` duplicate a slice of the schema. This is
the one place both sides are imported together; it fails when a column
the worker declares stops matching the API model (name, type class,
length, nullability, timezone-awareness, foreign-key target), or when
a duplicated literal drifts.
"""

import pytest
from app.models.audit_log import AuditLog
from app.models.dataset import Dataset
from app.models.extracted_record import MAX_RECORD_KEY_LENGTH, ExtractedRecord
from app.models.job import Job
from app.models.project import Project
from app.models.raw_document import RAW_DOCUMENT_STATUSES, RawDocument
from app.models.record_validation_failure import (
    MAX_FAILURES_PER_RUN,
    RecordValidationFailure,
)
from app.models.run_extraction import RunExtraction
from app.models.scrape_run import ScrapeRun
from app.models.scraper import Scraper, ScraperStatus
from app.models.target import Target
from app.schemas.scraper_configuration import (
    BrowserEngineConfig,
    HttpEngineConfig,
    ScrapyEngineConfig,
)
from sqlalchemy import Table
from worker.db import tables as worker_tables
from worker.db.context_builder import DEFAULT_TIMEOUT_SECONDS

from packages.pipeline import keys as pipeline_keys
from packages.pipeline import process as pipeline_process

_PAIRS = [
    (worker_tables.projects, Project),
    (worker_tables.scrapers, Scraper),
    (worker_tables.targets, Target),
    (worker_tables.jobs, Job),
    (worker_tables.scrape_runs, ScrapeRun),
    (worker_tables.datasets, Dataset),
    (worker_tables.extracted_records, ExtractedRecord),
    (worker_tables.record_validation_failures, RecordValidationFailure),
    (worker_tables.run_extractions, RunExtraction),
    (worker_tables.raw_documents, RawDocument),
    (worker_tables.audit_logs, AuditLog),
]


@pytest.mark.parametrize(("worker_table", "model"), _PAIRS, ids=[t.name for t, _ in _PAIRS])
def test_worker_table_matches_api_model(worker_table: Table, model: type) -> None:
    api_table = model.__table__  # type: ignore[attr-defined]
    assert worker_table.name == api_table.name
    for column in worker_table.columns:
        assert column.name in api_table.c, f"{worker_table.name}.{column.name} not in API model"
        api_col = api_table.c[column.name]
        where = f"{worker_table.name}.{column.name}"
        assert type(column.type) is type(api_col.type), f"{where}: type class differs"
        assert column.nullable == api_col.nullable, f"{where}: nullability differs"
        assert column.primary_key == api_col.primary_key, f"{where}: primary key differs"
        assert getattr(column.type, "length", None) == getattr(api_col.type, "length", None), (
            f"{where}: length differs"
        )
        assert getattr(column.type, "timezone", None) == getattr(api_col.type, "timezone", None), (
            f"{where}: timezone-awareness differs"
        )
        worker_fks = {fk.target_fullname for fk in column.foreign_keys}
        api_fks = {fk.target_fullname for fk in api_col.foreign_keys}
        assert worker_fks <= api_fks, f"{where}: foreign key {worker_fks - api_fks} not in API"


def test_active_status_literal_matches_api_enum() -> None:
    literal = worker_tables.SCRAPER_STATUS_ACTIVE
    assert literal == ScraperStatus.ACTIVE.value


def test_default_timeouts_match_api_config_schemas() -> None:
    api_defaults = {
        "HTTP": HttpEngineConfig().timeout_seconds,
        "BROWSER": BrowserEngineConfig().timeout_seconds,
        "SCRAPY": ScrapyEngineConfig().timeout_seconds,
    }
    worker_defaults = dict(DEFAULT_TIMEOUT_SECONDS)
    assert worker_defaults == api_defaults


def test_pipeline_limits_match_the_api_models() -> None:
    # packages/pipeline cannot import app.models; these literals mirror the
    # column length / cap the database and API enforce.
    assert pipeline_keys.MAX_RECORD_KEY_LENGTH == MAX_RECORD_KEY_LENGTH
    assert pipeline_process.MAX_FAILURES_PER_RUN == MAX_FAILURES_PER_RUN


def test_worker_never_writes_datasets_and_record_tables_are_insert_only() -> None:
    import inspect

    from worker.db import extraction

    source = inspect.getsource(extraction)
    for table in (
        "datasets",
        "extracted_records",
        "record_validation_failures",
        "run_extractions",
    ):
        assert f"update({table}" not in source, table
        assert f"delete({table}" not in source, table


def test_only_the_retention_module_deletes_record_versions() -> None:
    import inspect
    import pathlib

    import worker

    root = pathlib.Path(inspect.getfile(worker)).parent
    offenders = [
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if "delete(extracted_records" in path.read_text() and path.name != "retention.py"
    ]
    assert offenders == []


def test_raw_document_status_literals_are_stable() -> None:
    # The worker (stage 3+) writes these literals; changing the enum must
    # be a conscious, migrated change.
    assert RAW_DOCUMENT_STATUSES == ("PENDING", "AVAILABLE", "DELETING", "DELETED", "MISSING")
