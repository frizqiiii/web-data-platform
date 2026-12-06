"""phase8: raw documents + dataset version-retention fields

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-06

* raw_documents: metadata of the raw fetched body kept in object storage
  (one row per scrape run; states PENDING/AVAILABLE/DELETING/DELETED/
  MISSING; DELETED rows stay as tombstones). FKs are RESTRICT.
* datasets.version_keep_last / version_max_age_days: optional per-dataset
  record-version retention (NULL = keep everything, the Phase 7 behaviour).

Hand-written; constraint texts are kept in sync BY HAND with the models
(a unit test replays 0004..0010 against them).

Downgrade refuses while raw_documents has rows (the objects in storage
would become unreachable orphans) or while a dataset sets a retention
field (the policy would be silently lost); delete/clear them first.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("datasets", sa.Column("version_keep_last", sa.Integer(), nullable=True))
    op.add_column("datasets", sa.Column("version_max_age_days", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "ck_datasets_version_keep_last_positive",
        "datasets",
        "version_keep_last IS NULL OR version_keep_last >= 1",
    )
    op.create_check_constraint(
        "ck_datasets_version_max_age_days_positive",
        "datasets",
        "version_max_age_days IS NULL OR version_max_age_days >= 1",
    )

    op.create_table(
        "raw_documents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("scrape_run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("storage_provider", sa.String(length=32), nullable=False),
        sa.Column("bucket", sa.String(length=255), nullable=False),
        sa.Column("object_key", sa.String(length=512), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("content_length", sa.BigInteger(), nullable=False),
        sa.Column("content_type", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="PENDING", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("stored_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retention_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deletion_attempts", sa.Integer(), server_default="0", nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["scrape_run_id"], ["scrape_runs.id"], ondelete="RESTRICT"),
        sa.CheckConstraint(
            "status IN ('PENDING', 'AVAILABLE', 'DELETING', 'DELETED', 'MISSING')",
            name="ck_raw_documents_status",
        ),
        sa.CheckConstraint("char_length(content_hash) = 64", name="ck_raw_documents_hash_len"),
        sa.CheckConstraint("content_length >= 0", name="ck_raw_documents_length_non_negative"),
        sa.CheckConstraint(
            "deletion_attempts >= 0", name="ck_raw_documents_attempts_non_negative"
        ),
        sa.CheckConstraint(
            "status <> 'AVAILABLE' OR stored_at IS NOT NULL",
            name="ck_raw_documents_available_has_stored_at",
        ),
        sa.CheckConstraint(
            "status <> 'DELETED' OR deleted_at IS NOT NULL",
            name="ck_raw_documents_deleted_has_deleted_at",
        ),
    )
    op.create_unique_constraint(
        "uq_raw_documents_scrape_run_id", "raw_documents", ["scrape_run_id"]
    )
    op.create_unique_constraint(
        "uq_raw_documents_bucket_object_key", "raw_documents", ["bucket", "object_key"]
    )
    op.create_index("ix_raw_documents_org_created", "raw_documents", ["organization_id", "created_at"])
    op.create_index(
        "ix_raw_documents_retention_due",
        "raw_documents",
        ["retention_until"],
        postgresql_where=sa.text("status = 'AVAILABLE' AND retention_until IS NOT NULL"),
    )
    op.create_index(
        "ix_raw_documents_stale",
        "raw_documents",
        ["status", "created_at"],
        postgresql_where=sa.text("status IN ('PENDING', 'DELETING')"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    count = bind.execute(sa.text("SELECT count(*) FROM raw_documents")).scalar_one()
    if count:
        raise RuntimeError(
            f"Cannot downgrade 0010: raw_documents holds {count} row(s); dropping the table "
            "would orphan the objects in storage. Delete the documents (API or retention "
            "sweep) and the rows first."
        )
    policies = bind.execute(
        sa.text(
            "SELECT count(*) FROM datasets "
            "WHERE version_keep_last IS NOT NULL OR version_max_age_days IS NOT NULL"
        )
    ).scalar_one()
    if policies:
        raise RuntimeError(
            f"Cannot downgrade 0010: {policies} dataset(s) set a version-retention field; "
            "clear them first (the policy would be silently lost)."
        )
    op.drop_index("ix_raw_documents_stale", table_name="raw_documents")
    op.drop_index("ix_raw_documents_retention_due", table_name="raw_documents")
    op.drop_index("ix_raw_documents_org_created", table_name="raw_documents")
    op.drop_table("raw_documents")
    op.drop_constraint("ck_datasets_version_max_age_days_positive", "datasets", type_="check")
    op.drop_constraint("ck_datasets_version_keep_last_positive", "datasets", type_="check")
    op.drop_column("datasets", "version_max_age_days")
    op.drop_column("datasets", "version_keep_last")
