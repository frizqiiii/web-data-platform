"""phase6: jobs.schedule_id (lineage of scheduled jobs)

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-02

* jobs.schedule_id (nullable, FK schedules ON DELETE SET NULL): which
  schedule produced a job. NULL for manual runs. Deleting a schedule keeps
  its job history. Indexed for "jobs of this schedule" queries.

Hand-written; kept in sync BY HAND with app/models/job.py (the replay unit
test covers 0004..0008).

Downgrade refuses while any job references a schedule (it would silently
drop lineage); clear or archive that history first.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("schedule_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_jobs_schedule_id_schedules",
        "jobs",
        "schedules",
        ["schedule_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_jobs_schedule_id", "jobs", ["schedule_id"])


def downgrade() -> None:
    bind = op.get_bind()
    count = bind.execute(
        sa.text("SELECT count(*) FROM jobs WHERE schedule_id IS NOT NULL")
    ).scalar_one()
    if count:
        raise RuntimeError(
            f"Cannot downgrade 0008: {count} job(s) reference a schedule; dropping "
            "jobs.schedule_id would silently erase that lineage."
        )
    op.drop_index("ix_jobs_schedule_id", table_name="jobs")
    op.drop_constraint("fk_jobs_schedule_id_schedules", "jobs", type_="foreignkey")
    op.drop_column("jobs", "schedule_id")
