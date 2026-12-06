"""RawDocument model (Phase 8, ADR-018).

One row = metadata of the raw fetched body of ONE scrape run, kept in
object storage. The bytes never live in PostgreSQL. At most one row per
run (`uq_raw_documents_scrape_run_id`).

State machine (the row is written BEFORE the upload so an orphaned
object is always findable):

    PENDING --upload ok + run finished--> AVAILABLE
    PENDING --stale / upload failed-----> DELETING --> DELETED
    AVAILABLE --retention / API delete--> DELETING --> DELETED
    AVAILABLE --object gone-------------> MISSING

DELETED rows stay as tombstones (hash, length and timestamps survive;
the object is gone). Foreign keys are RESTRICT: a run or organization
with retained documents cannot be silently cascaded away.

`organization_id` is denormalized; filter by it in every query (ADR-004).
`object_key` is always `orgs/<organization_id>/raw/<scrape_run_id>`.
"""

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class RawDocumentStatus(enum.StrEnum):
    PENDING = "PENDING"
    AVAILABLE = "AVAILABLE"
    DELETING = "DELETING"
    DELETED = "DELETED"
    MISSING = "MISSING"


RAW_DOCUMENT_STATUSES: tuple[str, ...] = tuple(s.value for s in RawDocumentStatus)

_STATUS_LIST = ", ".join(f"'{s}'" for s in RAW_DOCUMENT_STATUSES)


class RawDocument(Base):
    __tablename__ = "raw_documents"
    __table_args__ = (
        UniqueConstraint("scrape_run_id", name="uq_raw_documents_scrape_run_id"),
        UniqueConstraint("bucket", "object_key", name="uq_raw_documents_bucket_object_key"),
        CheckConstraint(f"status IN ({_STATUS_LIST})", name="ck_raw_documents_status"),
        CheckConstraint("char_length(content_hash) = 64", name="ck_raw_documents_hash_len"),
        CheckConstraint("content_length >= 0", name="ck_raw_documents_length_non_negative"),
        CheckConstraint("deletion_attempts >= 0", name="ck_raw_documents_attempts_non_negative"),
        CheckConstraint(
            "status <> 'AVAILABLE' OR stored_at IS NOT NULL",
            name="ck_raw_documents_available_has_stored_at",
        ),
        CheckConstraint(
            "status <> 'DELETED' OR deleted_at IS NOT NULL",
            name="ck_raw_documents_deleted_has_deleted_at",
        ),
        Index("ix_raw_documents_org_created", "organization_id", "created_at"),
        Index(
            "ix_raw_documents_retention_due",
            "retention_until",
            postgresql_where=text("status = 'AVAILABLE' AND retention_until IS NOT NULL"),
        ),
        Index(
            "ix_raw_documents_stale",
            "status",
            "created_at",
            postgresql_where=text("status IN ('PENDING', 'DELETING')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="RESTRICT"), nullable=False
    )
    scrape_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("scrape_runs.id", ondelete="RESTRICT"), nullable=False
    )
    storage_provider: Mapped[str] = mapped_column(String(32), nullable=False)
    bucket: Mapped[str] = mapped_column(String(255), nullable=False)
    object_key: Mapped[str] = mapped_column(String(512), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    content_length: Mapped[int] = mapped_column(BigInteger, nullable=False)
    content_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=RawDocumentStatus.PENDING.value,
        server_default=RawDocumentStatus.PENDING.value,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    stored_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retention_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deletion_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
