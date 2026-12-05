"""ExtractedRecord model (Phase 7, ADR-016).

IMMUTABLE VERSIONS. A row is never updated. For one (dataset, record_key):

* the first time a key is seen -> version 1;
* a later scrape producing the SAME content as the latest version -> no new
  row (the pipeline counts it as "unchanged");
* a later scrape producing DIFFERENT content -> a new row, version + 1.

"Current" is the highest version per key. `uq_..._key_version` is the
integrity backstop for concurrent writers: of two runs racing to write
version N+1, one gets a unique violation and re-reads the latest version.
(There is deliberately no unique on content_hash: A -> B -> A must be
stored as three versions, not dropped.)

`data` is the NORMALIZED record (JSONB object). `content_hash` is the
SHA-256 of its canonical JSON. `record_key` is derived from the dataset's
`key_fields`; without key fields it equals `content_hash`.

Lineage (Section 23): `extracted_at`, `scraper_version`, `scrape_run_id`
(the master prompt's "target run"), `target_id`, `schema_version`, and
`source_content_hash` (SHA-256 of the raw document; Phase 8 links it to a
`raw_documents` row). Pointers to runs/scrapers/targets are SET NULL on
delete so records outlive them; the snapshot columns keep the facts.

Deviation from the master prompt sketch: no `updated_at` (rows are
immutable) and `scrape_run_id` replaces `target_run_id`.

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
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.scrape_run import MAX_URL_LENGTH

MAX_RECORD_KEY_LENGTH = 512


class ExtractedRecord(Base):
    __tablename__ = "extracted_records"
    __table_args__ = (
        UniqueConstraint(
            "dataset_id", "record_key", "version", name="uq_extracted_records_dataset_key_version"
        ),
        CheckConstraint("version >= 1", name="ck_extracted_records_version_positive"),
        CheckConstraint("schema_version >= 1", name="ck_extracted_records_schema_version_positive"),
        CheckConstraint(
            "scraper_version >= 1", name="ck_extracted_records_scraper_version_positive"
        ),
        CheckConstraint(
            "char_length(content_hash) = 64", name="ck_extracted_records_content_hash_len"
        ),
        CheckConstraint(
            "source_content_hash IS NULL OR char_length(source_content_hash) = 64",
            name="ck_extracted_records_source_hash_len",
        ),
        CheckConstraint("jsonb_typeof(data) = 'object'", name="ck_extracted_records_data_object"),
        Index(
            "ix_extracted_records_org_dataset_created",
            "organization_id",
            "dataset_id",
            "created_at",
        ),
        Index("ix_extracted_records_scrape_run_id", "scrape_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    organization_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    dataset_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False
    )
    record_key: Mapped[str] = mapped_column(String(MAX_RECORD_KEY_LENGTH), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    data: Mapped[dict] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    scraper_version: Mapped[int] = mapped_column(Integer, nullable=False)
    scrape_run_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("scrape_runs.id", ondelete="SET NULL"), nullable=True
    )
    scraper_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("scrapers.id", ondelete="SET NULL"), nullable=True
    )
    target_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("targets.id", ondelete="SET NULL"), nullable=True
    )
    source_url: Mapped[str | None] = mapped_column(String(MAX_URL_LENGTH), nullable=True)
    source_content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    extracted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
