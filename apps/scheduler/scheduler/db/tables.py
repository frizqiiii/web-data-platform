"""SQLAlchemy Core definitions of the tables the scheduler touches.

A DELIBERATE duplicate of a slice of the API's ORM models (ADR-015 D2,
same approach as ADR-011 for the worker): the scheduler must not import
`app.*`. `apps/api/tests/unit/test_scheduler_db_drift.py` fails when a
declared column's name, type class, length, nullability or timezone
awareness stops matching the API model, and
`apps/scheduler/tests/test_dispatch_equivalence_db.py` proves a scheduled
dispatch writes the same rows as the API's `dispatch_job`.

The scheduler READS schedules/scrapers/projects/targets, UPDATES
schedules, and INSERTS jobs and scrape_runs. Nothing else.
"""

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    func,
)
from sqlalchemy.dialects.postgresql import UUID

metadata = MetaData()

# Same literals as app.models (drift-tested).
SCRAPER_STATUS_ACTIVE = "ACTIVE"
JOB_STATUS_QUEUED = "QUEUED"
RUN_STATUS_QUEUED = "QUEUED"
MAX_IDEMPOTENCY_KEY_LENGTH = 128
MAX_URL_LENGTH = 2048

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
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("engine", String(20), nullable=False),
    Column("status", String(20), nullable=False),
    Column("version", Integer, nullable=False),
)

targets = Table(
    "targets",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("scraper_id", UUID(as_uuid=True), nullable=False),
    Column("url", Text(), nullable=False),
    Column("enabled", Boolean, nullable=False),
    Column("priority", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
)

schedules = Table(
    "schedules",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("organization_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("scraper_id", UUID(as_uuid=True), nullable=False),
    Column("cron_expression", String(100), nullable=False),
    Column("timezone", String(64), nullable=False),
    Column("enabled", Boolean, nullable=False),
    Column("misfire_policy", String(10), nullable=False),
    Column("misfire_grace_seconds", Integer, nullable=False),
    Column("next_run_at", DateTime(timezone=True), nullable=True),
    Column("last_run_at", DateTime(timezone=True), nullable=True),
    Column("updated_at", DateTime(timezone=True), nullable=False, onupdate=func.now()),
)

jobs = Table(
    "jobs",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("organization_id", UUID(as_uuid=True), nullable=False),
    Column("project_id", UUID(as_uuid=True), nullable=False),
    Column("scraper_id", UUID(as_uuid=True), nullable=False),
    Column("scraper_version", Integer, nullable=False),
    Column("status", String(20), nullable=False),
    Column("requested_by", UUID(as_uuid=True), nullable=True),
    Column("schedule_id", UUID(as_uuid=True), nullable=True),
    Column("idempotency_key", String(128), nullable=True),
    Column("max_attempts", Integer, nullable=False),
)

scrape_runs = Table(
    "scrape_runs",
    metadata,
    Column("id", UUID(as_uuid=True), primary_key=True),
    Column("job_id", UUID(as_uuid=True), nullable=False),
    Column("organization_id", UUID(as_uuid=True), nullable=False),
    Column("target_id", UUID(as_uuid=True), nullable=True),
    Column("target_url", String(2048), nullable=False),
    Column("attempt_number", Integer, nullable=False),
    Column("status", String(20), nullable=False),
    Column("engine", String(20), nullable=False),
)
