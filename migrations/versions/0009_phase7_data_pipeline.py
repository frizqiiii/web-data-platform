"""phase7: data pipeline tables

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-05

* datasets: typed extraction targets (`schema_definition`, `schema_version`).
* extracted_records: IMMUTABLE record versions; unique (dataset, key, version);
  lineage columns (ADR-016, Section 23).
* record_validation_failures: invalid records are tracked, never dropped;
  error paths and codes only, no values.
* run_extractions: one summary row per run; counters must balance.

Hand-written; constraint texts are kept in sync BY HAND with the models
(a unit test replays 0004..0009 against them).

Downgrade refuses while any of the four tables has rows (it would silently
destroy extracted data); export or delete them first.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("run_extractions", "record_validation_failures", "extracted_records", "datasets")


def _uuid(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, postgresql.UUID(as_uuid=True), nullable=nullable)


def _created_at() -> sa.Column[object]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "datasets",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _uuid("organization_id"),
        _uuid("project_id"),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("slug", sa.String(length=100), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("schema_definition", postgresql.JSONB(), nullable=False),
        sa.Column("schema_version", sa.Integer(), server_default="1", nullable=False),
        _uuid("created_by", nullable=True),
        _created_at(),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.CheckConstraint("schema_version >= 1", name="ck_datasets_schema_version_positive"),
        sa.CheckConstraint(
            "jsonb_typeof(schema_definition) = 'object'",
            name="ck_datasets_schema_definition_object",
        ),
    )
    op.create_unique_constraint("uq_datasets_project_id_slug", "datasets", ["project_id", "slug"])
    op.create_index(
        "ix_datasets_organization_id_created_at", "datasets", ["organization_id", "created_at"]
    )

    op.create_table(
        "extracted_records",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _uuid("organization_id"),
        _uuid("dataset_id"),
        sa.Column("record_key", sa.String(length=512), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("data", postgresql.JSONB(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("scraper_version", sa.Integer(), nullable=False),
        _uuid("scrape_run_id", nullable=True),
        _uuid("scraper_id", nullable=True),
        _uuid("target_id", nullable=True),
        sa.Column("source_url", sa.String(length=2048), nullable=True),
        sa.Column("source_content_hash", sa.String(length=64), nullable=True),
        sa.Column("extracted_at", sa.DateTime(timezone=True), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["dataset_id"], ["datasets.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["scrape_run_id"], ["scrape_runs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["scraper_id"], ["scrapers.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["target_id"], ["targets.id"], ondelete="SET NULL"),
        sa.CheckConstraint("version >= 1", name="ck_extracted_records_version_positive"),
        sa.CheckConstraint(
            "schema_version >= 1", name="ck_extracted_records_schema_version_positive"
        ),
        sa.CheckConstraint(
            "scraper_version >= 1", name="ck_extracted_records_scraper_version_positive"
        ),
        sa.CheckConstraint(
            "char_length(content_hash) = 64", name="ck_extracted_records_content_hash_len"
        ),
        sa.CheckConstraint(
            "source_content_hash IS NULL OR char_length(source_content_hash) = 64",
            name="ck_extracted_records_source_hash_len",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(data) = 'object'", name="ck_extracted_records_data_object"
        ),
    )
    op.create_unique_constraint(
        "uq_extracted_records_dataset_key_version",
        "extracted_records",
        ["dataset_id", "record_key", "version"],
    )
    op.create_index(
        "ix_extracted_records_org_dataset_created",
        "extracted_records",
        ["organization_id", "dataset_id", "created_at"],
    )
    op.create_index("ix_extracted_records_scrape_run_id", "extracted_records", ["scrape_run_id"])

    op.create_table(
        "record_validation_failures",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        _uuid("organization_id"),
        _uuid("dataset_id"),
        _uuid("scrape_run_id"),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("record_index", sa.Integer(), nullable=False),
        sa.Column("errors", postgresql.JSONB(), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["dataset_id"], ["datasets.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["scrape_run_id"], ["scrape_runs.id"], ondelete="CASCADE"),
        sa.CheckConstraint("record_index >= 0", name="ck_record_validation_failures_index"),
        sa.CheckConstraint(
            "jsonb_typeof(errors) = 'array'", name="ck_record_validation_failures_errors_array"
        ),
    )
    op.create_index(
        "ix_record_validation_failures_scrape_run_id",
        "record_validation_failures",
        ["scrape_run_id"],
    )
    op.create_index(
        "ix_record_validation_failures_org_dataset_created",
        "record_validation_failures",
        ["organization_id", "dataset_id", "created_at"],
    )

    op.create_table(
        "run_extractions",
        sa.Column("scrape_run_id", postgresql.UUID(as_uuid=True), primary_key=True),
        _uuid("organization_id"),
        _uuid("dataset_id"),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("records_found", sa.Integer(), nullable=False),
        sa.Column("records_invalid", sa.Integer(), nullable=False),
        sa.Column("records_duplicate", sa.Integer(), nullable=False),
        sa.Column("records_unchanged", sa.Integer(), nullable=False),
        sa.Column("records_created", sa.Integer(), nullable=False),
        sa.Column("records_updated", sa.Integer(), nullable=False),
        sa.Column(
            "failures_truncated", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column("source_content_hash", sa.String(length=64), nullable=False),
        sa.Column("source_content_length", sa.BigInteger(), nullable=False),
        _created_at(),
        sa.ForeignKeyConstraint(["scrape_run_id"], ["scrape_runs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["dataset_id"], ["datasets.id"], ondelete="CASCADE"),
        sa.CheckConstraint(
            "records_found >= 0 AND records_invalid >= 0 AND records_duplicate >= 0 "
            "AND records_unchanged >= 0 AND records_created >= 0 AND records_updated >= 0",
            name="ck_run_extractions_counts_non_negative",
        ),
        sa.CheckConstraint(
            "records_found = records_invalid + records_duplicate + records_unchanged "
            "+ records_created + records_updated",
            name="ck_run_extractions_counts_balance",
        ),
        sa.CheckConstraint(
            "schema_version >= 1", name="ck_run_extractions_schema_version_positive"
        ),
        sa.CheckConstraint(
            "char_length(source_content_hash) = 64", name="ck_run_extractions_source_hash_len"
        ),
        sa.CheckConstraint(
            "source_content_length >= 0", name="ck_run_extractions_source_length_non_negative"
        ),
    )
    op.create_index(
        "ix_run_extractions_org_dataset_created",
        "run_extractions",
        ["organization_id", "dataset_id", "created_at"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    for table in _TABLES:
        count = bind.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one()  # noqa: S608
        if count:
            raise RuntimeError(
                f"Cannot downgrade 0009: {table} holds {count} row(s); dropping the tables "
                "would destroy extracted data. Export or delete them first."
            )
    op.drop_index("ix_run_extractions_org_dataset_created", table_name="run_extractions")
    op.drop_table("run_extractions")
    op.drop_index(
        "ix_record_validation_failures_org_dataset_created", table_name="record_validation_failures"
    )
    op.drop_index(
        "ix_record_validation_failures_scrape_run_id", table_name="record_validation_failures"
    )
    op.drop_table("record_validation_failures")
    op.drop_index("ix_extracted_records_scrape_run_id", table_name="extracted_records")
    op.drop_index("ix_extracted_records_org_dataset_created", table_name="extracted_records")
    op.drop_table("extracted_records")
    op.drop_index("ix_datasets_organization_id_created_at", table_name="datasets")
    op.drop_table("datasets")
