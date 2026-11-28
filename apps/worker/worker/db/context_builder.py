"""Builds an `ExecutionContext` from a `scrape_runs` row (Phase 5a).

The queue message will carry only a `run_id` (Master Prompt §26: pass
references, not payloads). Everything else — organization, scraper,
configuration, URL — is loaded here from the database, so the message
is never an authority for tenant identity: `organization_id` in the
returned context always comes from the persisted run row.

One SELECT joins run -> job -> scraper -> project (+ LEFT JOIN target)
so all checks see a single consistent statement snapshot. Checks run
in this order, and each failure is a distinct exception so the caller
(Phase 5b) can record a precise, non-retryable outcome:

1. tenant-chain consistency (security first, §76)  -> ContextInconsistent
2. the target still exists and is enabled          -> TargetUnavailable
3. the scraper is still ACTIVE                     -> ScraperNotActive
4. scraper version still equals the job's snapshot -> ScraperVersionMismatch

`url` is the run's `target_url` SNAPSHOT, not the target's current URL:
the run records what was queued. The HTTP engine re-validates it for
SSRF at fetch time regardless (ADR-006/ADR-009).
"""

import uuid
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from worker.core.execution import ExecutionContext
from worker.db.tables import (
    SCRAPER_STATUS_ACTIVE,
    jobs,
    projects,
    scrape_runs,
    scrapers,
    targets,
)

# Mirrors the `timeout_seconds` defaults of app/schemas/
# scraper_configuration.py (drift-tested). Used only when a stored
# configuration lacks the key (e.g. an empty `{}` configuration).
DEFAULT_TIMEOUT_SECONDS: dict[str, int] = {"HTTP": 30, "BROWSER": 60, "SCRAPY": 30}
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 300


class ContextBuildError(Exception):
    """Base class: the run cannot be turned into an ExecutionContext.
    All subclasses are non-retryable by nature — repeating the same
    attempt cannot change a persisted inconsistency or policy state."""


class RunNotFound(ContextBuildError):
    pass


class ContextInconsistent(ContextBuildError):
    """The persisted rows disagree about ownership or identity. Never
    executed: this is a tenant-isolation guard, not a transient fault."""


class TargetUnavailable(ContextBuildError):
    """The target was deleted or disabled after the run was queued."""


class ScraperNotActive(ContextBuildError):
    """The scraper was disabled or archived after the run was queued."""


class ScraperVersionMismatch(ContextBuildError):
    """The scraper's configuration changed after the job snapshot
    (ADR-005 keeps no configuration history), so what would run is not
    what the job was created against."""

    def __init__(self, expected: int, actual: int) -> None:
        super().__init__(f"scraper version changed: job snapshot v{expected}, current v{actual}")
        self.expected = expected
        self.actual = actual


async def fetch_context_row(conn: AsyncConnection, run_id: uuid.UUID) -> dict[str, Any] | None:
    stmt = (
        select(
            scrape_runs.c.id.label("run_id"),
            scrape_runs.c.organization_id.label("run_organization_id"),
            scrape_runs.c.job_id.label("run_job_id"),
            scrape_runs.c.target_id.label("run_target_id"),
            scrape_runs.c.target_url.label("run_target_url"),
            scrape_runs.c.engine.label("run_engine"),
            jobs.c.organization_id.label("job_organization_id"),
            jobs.c.project_id.label("job_project_id"),
            jobs.c.scraper_id.label("job_scraper_id"),
            jobs.c.scraper_version.label("job_scraper_version"),
            jobs.c.created_at.label("job_created_at"),
            scrapers.c.project_id.label("scraper_project_id"),
            scrapers.c.engine.label("scraper_engine"),
            scrapers.c.configuration.label("scraper_configuration"),
            scrapers.c.credential_reference.label("scraper_credential_reference"),
            scrapers.c.status.label("scraper_status"),
            scrapers.c.version.label("scraper_version"),
            projects.c.organization_id.label("project_organization_id"),
            targets.c.scraper_id.label("target_scraper_id"),
            targets.c.enabled.label("target_enabled"),
        )
        .select_from(
            scrape_runs.join(jobs, jobs.c.id == scrape_runs.c.job_id)
            .join(scrapers, scrapers.c.id == jobs.c.scraper_id)
            .join(projects, projects.c.id == scrapers.c.project_id)
            .outerjoin(targets, targets.c.id == scrape_runs.c.target_id)
        )
        .where(scrape_runs.c.id == run_id)
    )
    result = await conn.execute(stmt)
    row = result.mappings().first()
    return dict(row) if row is not None else None


def assemble_context(row: Mapping[str, Any]) -> ExecutionContext:
    """Pure function: validate the joined row and build the context.
    Kept free of I/O so every rule is unit-testable without a database."""
    org = row["run_organization_id"]

    # 1. Tenant chain: every table in the chain must agree on ownership.
    if row["job_organization_id"] != org:
        raise ContextInconsistent("job belongs to a different organization than the run")
    if row["project_organization_id"] != org:
        raise ContextInconsistent("project belongs to a different organization than the run")
    if row["job_project_id"] != row["scraper_project_id"]:
        raise ContextInconsistent("job project does not match the scraper's project")
    if row["run_engine"] != row["scraper_engine"]:
        raise ContextInconsistent("run engine does not match the scraper's engine")
    if row["run_target_id"] is not None and row["target_scraper_id"] != row["job_scraper_id"]:
        raise ContextInconsistent("target does not belong to the job's scraper")

    # 2. Target: deleted (run.target_id was SET NULL) or disabled.
    if row["run_target_id"] is None:
        raise TargetUnavailable("target was deleted after the run was queued")
    if not row["target_enabled"]:
        raise TargetUnavailable("target was disabled after the run was queued")

    # 3. Scraper must still be ACTIVE.
    if row["scraper_status"] != SCRAPER_STATUS_ACTIVE:
        raise ScraperNotActive(f"scraper status is {row['scraper_status']}")

    # 4. Reproducibility: configuration must be the one the job was created against.
    if row["scraper_version"] != row["job_scraper_version"]:
        raise ScraperVersionMismatch(row["job_scraper_version"], row["scraper_version"])

    configuration = dict(row["scraper_configuration"] or {})
    return ExecutionContext(
        execution_id=row["run_id"],
        organization_id=org,
        project_id=row["job_project_id"],
        scraper_id=row["job_scraper_id"],
        target_id=row["run_target_id"],
        scraper_version=row["job_scraper_version"],
        engine=row["run_engine"],
        configuration=configuration,
        url=row["run_target_url"],
        requested_at=row["job_created_at"],
        timeout_seconds=_resolve_timeout(configuration, row["run_engine"]),
        credential_reference=row["scraper_credential_reference"],
    )


def _resolve_timeout(configuration: Mapping[str, Any], engine: str) -> int:
    value = configuration.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS.get(engine))
    # bool is an int subclass; True must not pass as "1 second".
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContextInconsistent("scraper configuration has no valid timeout_seconds")
    if not MIN_TIMEOUT_SECONDS <= value <= MAX_TIMEOUT_SECONDS:
        raise ContextInconsistent(
            f"timeout_seconds must be {MIN_TIMEOUT_SECONDS}-{MAX_TIMEOUT_SECONDS}, got {value}"
        )
    return value


async def build_execution_context(conn: AsyncConnection, run_id: uuid.UUID) -> ExecutionContext:
    row = await fetch_context_row(conn, run_id)
    if row is None:
        raise RunNotFound(str(run_id))
    return assemble_context(row)
