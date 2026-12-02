"""phase6: schedules

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-01

* schedules: recurring definition (cron + IANA timezone) for a scraper
  (ADR-015). `next_run_at` (UTC) is what the scheduler polls, through the
  partial index ix_schedules_due (enabled rows only). A Job remains one
  execution; firing a schedule creates a Job via the normal dispatch path.

Hand-written; literal lists kept in sync BY HAND with app/models/schedule.py
(a unit test replays 0004..0007 against the models).

Downgrade refuses while schedules has rows (it would silently destroy
user-defined schedules); export or delete them first.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "schedules",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("project_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("scraper_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("cron_expression", sa.String(length=100), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("misfire_policy", sa.String(length=10), server_default="SKIP", nullable=False),
        sa.Column("misfire_grace_seconds", sa.Integer(), server_default="3600", nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["scraper_id"], ["scrapers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.CheckConstraint(
            "misfire_policy IN ('SKIP','RUN_ONCE')", name="ck_schedules_misfire_policy"
        ),
        sa.CheckConstraint(
            "misfire_grace_seconds >= 0", name="ck_schedules_misfire_grace_non_negative"
        ),
    )
    op.create_index(
        "ix_schedules_organization_id_created_at",
        "schedules",
        ["organization_id", "created_at"],
    )
    op.create_index("ix_schedules_scraper_id", "schedules", ["scraper_id"])
    op.create_index(
        "ix_schedules_due",
        "schedules",
        ["next_run_at"],
        postgresql_where=sa.text("enabled IS TRUE"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    count = bind.execute(sa.text("SELECT count(*) FROM schedules")).scalar_one()
    if count:
        raise RuntimeError(
            f"Cannot downgrade 0007: schedules holds {count} row(s); dropping the table "
            "would destroy user-defined schedules. Export or delete them first."
        )
    op.drop_index("ix_schedules_due", table_name="schedules")
    op.drop_index("ix_schedules_scraper_id", table_name="schedules")
    op.drop_index("ix_schedules_organization_id_created_at", table_name="schedules")
    op.drop_table("schedules")
