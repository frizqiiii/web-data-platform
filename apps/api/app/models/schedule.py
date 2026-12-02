"""Schedule model (Phase 6, ADR-015).

A `Schedule` is a RECURRING definition: "run this scraper on this cron
expression in this timezone". It is not a `Job`: a Job stays one
requested execution (ADR-010). Each time a schedule fires, the scheduler
creates exactly one Job through the same dispatch pipeline as a manual
run (Section 25).

`next_run_at` is the next fire instant in UTC and the only thing the
scheduler polls. NULL means "nothing to fire" (disabled, or the cron
expression has no future occurrence). `last_run_at` is the most recent
fire instant that was dispatched or deliberately skipped.

`organization_id` and `project_id` are denormalized from the scraper's
ownership chain, set by the service layer from a caller-verified
organization, never from client input (ADR-004).

Status-like columns are String + CheckConstraint (not native ENUM); the
value lists are kept in sync with migration 0007 by a unit test.
"""

import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin

MAX_CRON_LENGTH = 100
MAX_TIMEZONE_LENGTH = 64
DEFAULT_MISFIRE_GRACE_SECONDS = 3600


class MisfirePolicy(StrEnum):
    # Fire times missed while the scheduler was down are dropped.
    SKIP = "SKIP"
    # At most ONE catch-up run for the missed fire times, and only if the
    # latest missed fire is within misfire_grace_seconds.
    RUN_ONCE = "RUN_ONCE"


class Schedule(TimestampMixin, Base):
    __tablename__ = "schedules"
    __table_args__ = (
        CheckConstraint(
            "misfire_policy IN ('SKIP','RUN_ONCE')", name="ck_schedules_misfire_policy"
        ),
        CheckConstraint(
            "misfire_grace_seconds >= 0", name="ck_schedules_misfire_grace_non_negative"
        ),
        Index("ix_schedules_organization_id_created_at", "organization_id", "created_at"),
        Index("ix_schedules_scraper_id", "scraper_id"),
        # The scheduler's only hot query: enabled schedules that are due.
        Index("ix_schedules_due", "next_run_at", postgresql_where=text("enabled IS TRUE")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    scraper_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("scrapers.id", ondelete="CASCADE"), nullable=False
    )
    cron_expression: Mapped[str] = mapped_column(String(MAX_CRON_LENGTH), nullable=False)
    # IANA name, e.g. "Asia/Jakarta"; validated with zoneinfo at the API boundary.
    timezone: Mapped[str] = mapped_column(String(MAX_TIMEZONE_LENGTH), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    misfire_policy: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default=MisfirePolicy.SKIP.value,
        server_default=MisfirePolicy.SKIP.value,
    )
    misfire_grace_seconds: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=DEFAULT_MISFIRE_GRACE_SECONDS,
        server_default=str(DEFAULT_MISFIRE_GRACE_SECONDS),
    )
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
