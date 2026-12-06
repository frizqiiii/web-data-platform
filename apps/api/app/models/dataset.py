"""Dataset model (Phase 7, ADR-016).

A `Dataset` is the typed target of an extraction: its `schema_definition`
says which fields a record has, their types, which are required, and which
fields form the record key (`key_fields`). Records are validated and
normalized against it by the worker pipeline (packages/pipeline).

`schema_version` starts at 1 and is bumped by the service layer whenever
`schema_definition` changes, so every stored record can say which schema it
was validated against (Section 23 lineage).

`organization_id` is denormalized and set from a caller-verified project,
never from client input (ADR-004); filter by it in every query.
"""

import uuid

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class Dataset(TimestampMixin, Base):
    __tablename__ = "datasets"
    __table_args__ = (
        UniqueConstraint("project_id", "slug", name="uq_datasets_project_id_slug"),
        CheckConstraint("schema_version >= 1", name="ck_datasets_schema_version_positive"),
        CheckConstraint(
            "jsonb_typeof(schema_definition) = 'object'",
            name="ck_datasets_schema_definition_object",
        ),
        CheckConstraint(
            "version_keep_last IS NULL OR version_keep_last >= 1",
            name="ck_datasets_version_keep_last_positive",
        ),
        CheckConstraint(
            "version_max_age_days IS NULL OR version_max_age_days >= 1",
            name="ck_datasets_version_max_age_days_positive",
        ),
        Index("ix_datasets_organization_id_created_at", "organization_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    schema_definition: Mapped[dict] = mapped_column(JSONB, nullable=False)
    schema_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    # Phase 8 (ADR-018): per-dataset record-version retention. NULL = keep
    # everything (the Phase 7 behaviour). The latest version is never deleted.
    version_keep_last: Mapped[int | None] = mapped_column(Integer, nullable=True)
    version_max_age_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
