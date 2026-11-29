"""SQLAlchemy Core definitions of the tables the worker reads.

Only the columns the worker actually needs are declared, and only for
tables it touches. These are a DELIBERATE duplicate of the API's ORM
models (ADR-011): `apps/api/tests/unit/test_worker_db_drift.py` fails
if a declared column's name, type class, length or nullability stops
matching the API model, so a migration that changes one side cannot
silently leave the other behind.

Phase 5a read `scrape_runs`, `jobs`, `scrapers`, `projects` and
`targets` to build an `ExecutionContext`. Phase 5b adds the columns the
worker WRITES (status, timestamps and the classified outcome on
`scrape_runs`; status/timestamps on `jobs`). The worker still never
inserts or deletes rows and never touches scrapers/targets/projects.
"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

metadata = MetaData()

# Same literal as app.models.scraper.ScraperStatus.ACTIVE (drift-tested).
SCRAPER_STATUS_ACTIVE = "ACTIVE"

# Same literals as app.models.job.JobStatus / app.models.scrape_run.
# ScrapeRunStatus (drift-tested in test_worker_db_drift.py).
JOB_STATUS_QUEUED = "QUEUED"
JOB_STATUS_RUNNING = "RUNNING"
JOB_STATUS_SUCCEEDED = "SUCCEEDED"
JOB_STATUS_FAILED = "FAILED"
RUN_STATUS_QUEUED = "QUEUED"
RUN_STATUS_RUNNING = "RUNNING"
RUN_STATUS_SUCCEEDED = "SUCCEEDED"
RUN_STATUS_FAILED = "FAILED"

projects = Table(
    "projects",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("organization_id", UUID(as_uuid=True), nullable=False),
)

scrapers = Table(
    "scrapers",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False),
    Column("engine", String(20), nullable=False),
    Column("configuration", JSONB, nullable=False),
    Column("credential_reference", String(255), nullable=True),
    Column("status", String(20), nullable=False),
    Column("version", Integer, nullable=False),
)

targets = Table(
    "targets",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("scraper_id", UUID(as_uuid=True), ForeignKey("scrapers.id"), nullable=False),
    Column("url", Text(), nullable=False),
    Column("enabled", Boolean, nullable=False),
)

jobs = Table(
    "jobs",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("organization_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), ForeignKey("projects.id"), nullable=False),
    Column("scraper_id", UUID(as_uuid=True), ForeignKey("scrapers.id"), nullable=False),
    Column("scraper_version", Integer, nullable=False),
    Column("status", String(20), nullable=False),
    Column("max_attempts", Integer, nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=True),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, onupdate=func.now()),
)

scrape_runs = Table(
    "scrape_runs",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("job_id", UUID(as_uuid=True), ForeignKey("jobs.id"), nullable=False),
    Column("organization_id", UUID(as_uuid=True), nullable=False),
    Column("target_id", UUID(as_uuid=True), ForeignKey("targets.id"), nullable=True),
    Column("target_url", String(2048), nullable=False),
    Column("attempt_number", Integer, nullable=False),
    Column("status", String(20), nullable=False),
    Column("engine", String(20), nullable=False),
    Column("final_url", String(2048), nullable=True),
    Column("http_status", Integer, nullable=True),
    Column("content_type", String(255), nullable=True),
    Column("response_size_bytes", BigInteger, nullable=True),
    Column("duration_ms", Integer, nullable=True),
    Column("safe_response_headers", JSONB, nullable=True),
    Column("error_category", String(40), nullable=True),
    Column("error_message", String(500), nullable=True),
    Column("error_retryable", Boolean, nullable=True),
    Column("started_at", DateTime(timezone=True), nullable=True),
    Column("finished_at", DateTime(timezone=True), nullable=True),
    Column("not_before", DateTime(timezone=True), nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, onupdate=func.now()),
)

# Phase 5c (ADR-013). The worker only INSERTs here (idempotent on run_id).
dead_letters = Table(
    "dead_letters",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("organization_id", UUID(as_uuid=True), nullable=False),
    Column("job_id", UUID(as_uuid=True), ForeignKey("jobs.id"), nullable=False),
    Column("run_id", UUID(as_uuid=True), ForeignKey("scrape_runs.id"), nullable=False),
    Column("scraper_id", UUID(as_uuid=True), ForeignKey("scrapers.id"), nullable=False),
    Column("target_id", UUID(as_uuid=True), ForeignKey("targets.id"), nullable=True),
    Column("task_id", String(155), nullable=True),
    Column("error_category", String(40), nullable=False),
    Column("error_message", String(500), nullable=False),
    Column("attempts", Integer, nullable=False),
    Column("first_failed_at", DateTime(timezone=True), nullable=True),
    Column("last_failed_at", DateTime(timezone=True), nullable=False),
    Column("traceback", Text(), nullable=True),
)
