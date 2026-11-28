"""Drift guard: worker/db definitions vs the API's ORM models (ADR-011).

The worker must not import `app.*` in production code, so its Core
tables in `worker.db.tables` duplicate a slice of the schema. This is
the one place both sides are imported together; it fails when a column
the worker declares stops matching the API model (name, type class,
length, nullability, timezone-awareness, foreign-key target), or when
a duplicated literal drifts.
"""

import pytest
from app.models.job import Job
from app.models.project import Project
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

_PAIRS = [
    (worker_tables.projects, Project),
    (worker_tables.scrapers, Scraper),
    (worker_tables.targets, Target),
    (worker_tables.jobs, Job),
    (worker_tables.scrape_runs, ScrapeRun),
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
