"""RunExtraction model (Phase 7, ADR-016).

At most one row per scrape run (the run id is the primary key): the
summary of what the pipeline did with the fetched document. Written in the
SAME transaction that finishes the run, so a run is SUCCEEDED with
extraction output if and only if this row (and its records) exist.

Counters partition the parsed batch, enforced by `ck_..._counts_balance`:

    records_found = records_invalid + records_duplicate
                  + records_unchanged + records_created + records_updated

* invalid    failed validation (see record_validation_failures)
* duplicate  a repeated record key inside the same batch (first one wins)
* unchanged  identical to the latest stored version of that key
* created    new key, version 1
* updated    existing key with changed content, version + 1

`source_content_hash` / `source_content_length` describe the raw document
(Phase 8 attaches the stored raw document to them).

`organization_id` is denormalized; filter by it in every query (ADR-004).
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class RunExtraction(Base):
    __tablename__ = "run_extractions"
    __table_args__ = (
        CheckConstraint(
            "records_found >= 0 AND records_invalid >= 0 AND records_duplicate >= 0 "
            "AND records_unchanged >= 0 AND records_created >= 0 AND records_updated >= 0",
            name="ck_run_extractions_counts_non_negative",
        ),
        CheckConstraint(
            "records_found = records_invalid + records_duplicate + records_unchanged "
            "+ records_created + records_updated",
            name="ck_run_extractions_counts_balance",
        ),
        CheckConstraint("schema_version >= 1", name="ck_run_extractions_schema_version_positive"),
        CheckConstraint(
            "char_length(source_content_hash) = 64", name="ck_run_extractions_source_hash_len"
        ),
        CheckConstraint(
            "source_content_length >= 0", name="ck_run_extractions_source_length_non_negative"
        ),
        Index(
            "ix_run_extractions_org_dataset_created",
            "organization_id",
            "dataset_id",
            "created_at",
        ),
    )

    scrape_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("scrape_runs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False
    )
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    records_found: Mapped[int] = mapped_column(Integer, nullable=False)
    records_invalid: Mapped[int] = mapped_column(Integer, nullable=False)
    records_duplicate: Mapped[int] = mapped_column(Integer, nullable=False)
    records_unchanged: Mapped[int] = mapped_column(Integer, nullable=False)
    records_created: Mapped[int] = mapped_column(Integer, nullable=False)
    records_updated: Mapped[int] = mapped_column(Integer, nullable=False)
    failures_truncated: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    source_content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source_content_length: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
