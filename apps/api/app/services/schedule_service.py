"""Schedule business logic (Phase 6 stage 5, ADR-015).

RULES
- `organization_id` / `project_id` of a schedule are copied from the
  caller-verified scraper (app/api/deps.py::require_scraper_role), never
  from client input (ADR-004).
- Cron/timezone validation and fire-time computation come from
  `packages.scheduling`, the same module the scheduler uses.
- `next_run_at` is the only thing the scheduler polls. This module keeps
  it consistent: set when a schedule is created enabled, recomputed from
  "now" on any cron/timezone change and on resume (a paused period is
  never "caught up"), and NULL while paused.
- Mutations only touch the columns that changed, so they never overwrite
  the `next_run_at` / `last_run_at` the scheduler advanced concurrently.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.schedule import Schedule
from app.models.scraper import Scraper, ScraperStatus
from packages.scheduling.firetime import (
    InvalidCronExpression,
    InvalidTimezone,
    load_timezone,
    next_fire_time,
    validate_cron,
)

MAX_SCHEDULES_PER_SCRAPER = 20


class ScheduleServiceError(Exception):
    pass


class InvalidScheduleDefinition(ScheduleServiceError):
    """Bad cron expression, unknown timezone, or no future occurrence."""


class ScraperArchived(ScheduleServiceError):
    pass


class ScheduleLimitReached(ScheduleServiceError):
    pass


def compute_definition(
    cron_expression: str, timezone: str, *, now: datetime
) -> tuple[str, datetime]:
    """Validate and return (normalized_cron, next_fire_utc)."""
    try:
        normalized = validate_cron(cron_expression)
        load_timezone(timezone)
        upcoming = next_fire_time(normalized, timezone, now)
    except (InvalidCronExpression, InvalidTimezone) as exc:
        raise InvalidScheduleDefinition(str(exc)) from exc
    if upcoming is None:
        raise InvalidScheduleDefinition("cron expression has no future occurrence")
    return normalized, upcoming


async def create_schedule(
    db: AsyncSession,
    *,
    scraper: Scraper,
    organization_id: uuid.UUID,
    created_by: uuid.UUID,
    cron_expression: str,
    timezone: str,
    enabled: bool,
    misfire_policy: str,
    misfire_grace_seconds: int,
    now: datetime | None = None,
) -> Schedule:
    now = now or datetime.now(UTC)
    if scraper.status == ScraperStatus.ARCHIVED.value:
        raise ScraperArchived("cannot schedule an archived scraper")
    existing = await db.scalar(
        select(func.count()).select_from(Schedule).where(Schedule.scraper_id == scraper.id)
    )
    # Soft cap: two concurrent creates can overshoot by one. Acceptable for
    # an abuse guard (not a uniqueness invariant).
    if (existing or 0) >= MAX_SCHEDULES_PER_SCRAPER:
        raise ScheduleLimitReached(
            f"a scraper can have at most {MAX_SCHEDULES_PER_SCRAPER} schedules"
        )
    normalized, upcoming = compute_definition(cron_expression, timezone, now=now)
    schedule = Schedule(
        id=uuid.uuid4(),
        organization_id=organization_id,
        project_id=scraper.project_id,
        scraper_id=scraper.id,
        cron_expression=normalized,
        timezone=timezone,
        enabled=enabled,
        misfire_policy=misfire_policy,
        misfire_grace_seconds=misfire_grace_seconds,
        next_run_at=upcoming if enabled else None,
        created_by=created_by,
    )
    db.add(schedule)
    await db.flush()
    await db.refresh(schedule)  # server-side created_at / updated_at
    return schedule


def apply_update(
    schedule: Schedule,
    *,
    cron_expression: str | None,
    timezone: str | None,
    misfire_policy: str | None,
    misfire_grace_seconds: int | None,
    now: datetime | None = None,
) -> list[str]:
    """Apply a partial update; return the names of the fields that changed."""
    now = now or datetime.now(UTC)
    changed: list[str] = []

    new_cron = schedule.cron_expression if cron_expression is None else cron_expression
    new_tz = schedule.timezone if timezone is None else timezone
    if cron_expression is not None or timezone is not None:
        normalized, upcoming = compute_definition(new_cron, new_tz, now=now)
        if normalized != schedule.cron_expression:
            schedule.cron_expression = normalized
            changed.append("cron_expression")
        if new_tz != schedule.timezone:
            schedule.timezone = new_tz
            changed.append("timezone")
        if changed and schedule.enabled:
            schedule.next_run_at = upcoming
    if misfire_policy is not None and misfire_policy != schedule.misfire_policy:
        schedule.misfire_policy = misfire_policy
        changed.append("misfire_policy")
    if (
        misfire_grace_seconds is not None
        and misfire_grace_seconds != schedule.misfire_grace_seconds
    ):
        schedule.misfire_grace_seconds = misfire_grace_seconds
        changed.append("misfire_grace_seconds")
    return changed


def pause(schedule: Schedule) -> bool:
    """True if the state changed (idempotent otherwise)."""
    if not schedule.enabled:
        return False
    schedule.enabled = False
    schedule.next_run_at = None
    return True


def resume(schedule: Schedule, *, now: datetime | None = None) -> bool:
    """True if the state changed. The next fire is computed from `now`;
    fire times that passed while paused are never caught up."""
    if schedule.enabled:
        return False
    now = now or datetime.now(UTC)
    _, upcoming = compute_definition(schedule.cron_expression, schedule.timezone, now=now)
    schedule.enabled = True
    schedule.next_run_at = upcoming
    return True


async def list_schedules(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    scraper_id: uuid.UUID | None = None,
    enabled: bool | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[Schedule]:
    # Every query is scoped by organization_id (ADR-004), even when a
    # scraper_id is given.
    stmt = select(Schedule).where(Schedule.organization_id == organization_id)
    if scraper_id is not None:
        stmt = stmt.where(Schedule.scraper_id == scraper_id)
    if enabled is not None:
        stmt = stmt.where(Schedule.enabled.is_(enabled))
    stmt = stmt.order_by(Schedule.created_at.desc(), Schedule.id).limit(limit).offset(offset)
    return list((await db.scalars(stmt)).all())
