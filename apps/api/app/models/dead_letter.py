"""DeadLetter model (Phase 5c, ADR-013).

One row per terminally failed run: a non-retryable error, or retries
exhausted. Written by the worker (worker/db/writes.py); the API only
reads it (no endpoint yet). `run_id` is unique (idempotent recording)
and is the payload reference: the queue message is only the run id.

`organization_id` is denormalized and must be filtered in every query
(ADR-004). `traceback` is filled only for INTERNAL_ERROR, holds frames
only (no exception text, which could contain secrets), is capped, and
must never be returned to normal roles.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin
from app.models.scrape_run import MAX_ERROR_MESSAGE_LENGTH

MAX_TRACEBACK_LENGTH = 4000


class DeadLetter(TimestampMixin, Base):
    __tablename__ = "dead_letters"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_dead_letters_run_id"),
        CheckConstraint(
            "error_category IN ("
            "'VALIDATION_ERROR','SSRF_BLOCKED','DNS_FAILURE','CONNECTION_TIMEOUT',"
            "'READ_TIMEOUT','TLS_FAILURE','CONNECTION_FAILURE','HTTP_ERROR',"
            "'REDIRECT_BLOCKED','RESPONSE_TOO_LARGE','BROWSER_FAILURE','PARSER_FAILURE',"
            "'ENGINE_UNSUPPORTED','CREDENTIAL_UNAVAILABLE','INTERNAL_ERROR')",
            name="ck_dead_letters_error_category",
        ),
        CheckConstraint("attempts >= 1", name="ck_dead_letters_attempts_positive"),
        Index("ix_dead_letters_organization_id_created_at", "organization_id", "created_at"),
        Index("ix_dead_letters_job_id", "job_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False
    )
    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("scrape_runs.id", ondelete="CASCADE"), nullable=False
    )
    scraper_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("scrapers.id", ondelete="CASCADE"), nullable=False
    )
    target_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("targets.id", ondelete="SET NULL"), nullable=True
    )
    task_id: Mapped[str | None] = mapped_column(String(155), nullable=True)
    error_category: Mapped[str] = mapped_column(String(40), nullable=False)
    error_message: Mapped[str] = mapped_column(String(MAX_ERROR_MESSAGE_LENGTH), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False)
    first_failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_failed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    traceback: Mapped[str | None] = mapped_column(Text(), nullable=True)
