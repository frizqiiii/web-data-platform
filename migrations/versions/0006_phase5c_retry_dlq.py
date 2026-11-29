"""phase5c: retry scheduling column and dead_letters

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-28

* scrape_runs.not_before (nullable): earliest time a QUEUED run should
  start. Set on retry rows (now + jittered backoff); the sweeper uses
  coalesce(not_before, created_at) to find QUEUED runs whose message was
  never delivered.
* dead_letters: one row per terminally failed run (non-retryable error
  or retries exhausted), tenant-scoped (organization_id). `run_id` is
  unique, so recording is idempotent, and doubles as the payload
  reference (the queue message is just the run id). `traceback` is only
  filled for INTERNAL_ERROR (frames only, no exception text) and must
  not be exposed to normal roles.

Hand-written; literal lists kept in sync BY HAND with app/models
(a unit test replays 0004..0006 against the models).

Downgrade refuses while dead_letters has rows (it would silently destroy
the DLQ); archive or clear them first.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ERROR_CATEGORIES = (
    "'VALIDATION_ERROR','SSRF_BLOCKED','DNS_FAILURE','CONNECTION_TIMEOUT',"
    "'READ_TIMEOUT','TLS_FAILURE','CONNECTION_FAILURE','HTTP_ERROR',"
    "'REDIRECT_BLOCKED','RESPONSE_TOO_LARGE','BROWSER_FAILURE','PARSER_FAILURE',"
    "'ENGINE_UNSUPPORTED','CREDENTIAL_UNAVAILABLE','INTERNAL_ERROR'"
)


def upgrade() -> None:
    op.add_column(
        "scrape_runs", sa.Column("not_before", sa.DateTime(timezone=True), nullable=True)
    )

    op.create_table(
        "dead_letters",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("scraper_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("target_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("task_id", sa.String(length=155), nullable=True),
        sa.Column("error_category", sa.String(length=40), nullable=False),
        sa.Column("error_message", sa.String(length=500), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("first_failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_failed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("traceback", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["run_id"], ["scrape_runs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["scraper_id"], ["scrapers.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["target_id"], ["targets.id"], ondelete="SET NULL"),
        sa.CheckConstraint(
            f"error_category IN ({_ERROR_CATEGORIES})", name="ck_dead_letters_error_category"
        ),
        sa.CheckConstraint("attempts >= 1", name="ck_dead_letters_attempts_positive"),
    )
    op.create_unique_constraint("uq_dead_letters_run_id", "dead_letters", ["run_id"])
    op.create_index(
        "ix_dead_letters_organization_id_created_at",
        "dead_letters",
        ["organization_id", "created_at"],
    )
    op.create_index("ix_dead_letters_job_id", "dead_letters", ["job_id"])


def downgrade() -> None:
    bind = op.get_bind()
    count = bind.execute(sa.text("SELECT count(*) FROM dead_letters")).scalar_one()
    if count:
        raise RuntimeError(
            f"Cannot downgrade 0006: dead_letters holds {count} row(s); dropping the table "
            "would destroy the dead-letter queue. Archive or clear them first."
        )
    op.drop_index("ix_dead_letters_job_id", table_name="dead_letters")
    op.drop_index("ix_dead_letters_organization_id_created_at", table_name="dead_letters")
    op.drop_constraint("uq_dead_letters_run_id", "dead_letters", type_="unique")
    op.drop_table("dead_letters")
    op.drop_column("scrape_runs", "not_before")
