"""RecordValidationFailure model (Phase 7, ADR-016).

"Invalid records must not silently disappear" (Section 20). One row per
record that failed validation. `errors` is a JSON array of
`{"path": "...", "code": "..."}` objects: field paths and stable error
codes ONLY, never the offending values (they may be personal or secret).
`record_index` is the record's position in the parsed batch.

Rows per run are capped (MAX_FAILURES_PER_RUN); the exact number of invalid
records is always in `run_extractions.records_invalid`, and
`run_extractions.failures_truncated` says when rows were dropped.

`organization_id` is denormalized; filter by it in every query (ADR-004).
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

MAX_FAILURES_PER_RUN = 100


class RecordValidationFailure(Base):
    __tablename__ = "record_validation_failures"
    __table_args__ = (
        CheckConstraint("record_index >= 0", name="ck_record_validation_failures_index"),
        CheckConstraint(
            "jsonb_typeof(errors) = 'array'", name="ck_record_validation_failures_errors_array"
        ),
        Index("ix_record_validation_failures_scrape_run_id", "scrape_run_id"),
        Index(
            "ix_record_validation_failures_org_dataset_created",
            "organization_id",
            "dataset_id",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False
    )
    scrape_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("scrape_runs.id", ondelete="CASCADE"), nullable=False
    )
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    record_index: Mapped[int] = mapped_column(Integer, nullable=False)
    errors: Mapped[list] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
