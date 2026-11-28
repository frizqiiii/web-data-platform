"""SQLAlchemy Core definitions of the tables the worker reads.

Only the columns the worker actually needs are declared, and only for
tables it touches. These are a DELIBERATE duplicate of the API's ORM
models (ADR-011): `apps/api/tests/unit/test_worker_db_drift.py` fails
if a declared column's name, type class, length or nullability stops
matching the API model, so a migration that changes one side cannot
silently leave the other behind.

Phase 5a is read-only: the worker reads `scrape_runs`, `jobs`,
`scrapers`, `projects` and `targets` to build an `ExecutionContext`.
Write access (recording results) arrives in Phase 5b.
"""

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Table,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

metadata = MetaData()

# Same literal as app.models.scraper.ScraperStatus.ACTIVE (drift-tested).
SCRAPER_STATUS_ACTIVE = "ACTIVE"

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
    Column("created_at", DateTime(timezone=True), nullable=False),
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
)
