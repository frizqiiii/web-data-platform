"""Schedule request/response schemas (Phase 6 stage 5, ADR-015).

Cron and timezone are only length-checked here; the real validation
(5-field cron, IANA zone, "has a future occurrence") lives in
`packages.scheduling` and is applied by the service layer, so the same
rules protect create and update and the scheduler computes fire times
with the exact same code.
"""

from datetime import datetime
from typing import Self

from pydantic import BaseModel, Field, model_validator

from app.models.schedule import (
    DEFAULT_MISFIRE_GRACE_SECONDS,
    MAX_CRON_LENGTH,
    MAX_TIMEZONE_LENGTH,
    MisfirePolicy,
)

# One week: a catch-up run older than this is never useful.
MAX_MISFIRE_GRACE_SECONDS = 7 * 24 * 3600


class ScheduleCreate(BaseModel):
    cron_expression: str = Field(min_length=1, max_length=MAX_CRON_LENGTH)
    timezone: str = Field(default="UTC", min_length=1, max_length=MAX_TIMEZONE_LENGTH)
    enabled: bool = True
    misfire_policy: MisfirePolicy = MisfirePolicy.SKIP
    misfire_grace_seconds: int = Field(
        default=DEFAULT_MISFIRE_GRACE_SECONDS, ge=0, le=MAX_MISFIRE_GRACE_SECONDS
    )


class ScheduleUpdate(BaseModel):
    """`enabled` is deliberately absent: pausing and resuming have their
    own endpoints (different role, and resume recomputes `next_run_at`)."""

    cron_expression: str | None = Field(default=None, min_length=1, max_length=MAX_CRON_LENGTH)
    timezone: str | None = Field(default=None, min_length=1, max_length=MAX_TIMEZONE_LENGTH)
    misfire_policy: MisfirePolicy | None = None
    misfire_grace_seconds: int | None = Field(default=None, ge=0, le=MAX_MISFIRE_GRACE_SECONDS)

    @model_validator(mode="after")
    def _require_a_change(self) -> Self:
        if all(
            v is None
            for v in (
                self.cron_expression,
                self.timezone,
                self.misfire_policy,
                self.misfire_grace_seconds,
            )
        ):
            raise ValueError("at least one field must be provided")
        return self


class ScheduleResponse(BaseModel):
    id: str
    organization_id: str
    project_id: str
    scraper_id: str
    cron_expression: str
    timezone: str
    enabled: bool
    misfire_policy: str
    misfire_grace_seconds: int
    next_run_at: datetime | None
    last_run_at: datetime | None
    created_at: datetime
    updated_at: datetime
