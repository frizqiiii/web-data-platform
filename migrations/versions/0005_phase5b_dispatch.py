"""phase5b: dispatch (QUEUED status, idempotency key, max_attempts)

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-28

Changes (ADR-012):

* jobs: status gains QUEUED; new `idempotency_key` (nullable, partial
  unique index per organization) and `max_attempts` (snapshot of the
  retry budget at dispatch time; >= 1).
* scrape_runs: status gains QUEUED; `started_at` becomes nullable with
  no server default (a QUEUED run has not started); the outcome
  consistency CHECK is rewritten for the 4 states; `error_category`
  gains INTERNAL_ERROR (unexpected worker-side failure, never
  retryable; pulled forward from 5c because the 5b task must be able
  to record one).

Hand-written; the literal value lists are kept in sync BY HAND with
app/models/{job,scrape_run}.py (a unit test compares them).

Downgrade refuses (raises) while QUEUED rows, INTERNAL_ERROR rows or
rows with a NULL started_at exist, instead of silently rewriting or
deleting history. Verified by `alembic upgrade/downgrade/upgrade`
in CI and locally.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_ERROR_CATEGORIES = (
    "'VALIDATION_ERROR','SSRF_BLOCKED','DNS_FAILURE','CONNECTION_TIMEOUT',"
    "'READ_TIMEOUT','TLS_FAILURE','CONNECTION_FAILURE','HTTP_ERROR',"
    "'REDIRECT_BLOCKED','RESPONSE_TOO_LARGE','BROWSER_FAILURE','PARSER_FAILURE',"
    "'ENGINE_UNSUPPORTED','CREDENTIAL_UNAVAILABLE'"
)
_NEW_ERROR_CATEGORIES = _OLD_ERROR_CATEGORIES + ",'INTERNAL_ERROR'"


def _error_category_check(values: str) -> str:
    return f"error_category IS NULL OR error_category IN ({values})"


_OLD_OUTCOME = (
    "(status = 'RUNNING' AND error_category IS NULL AND error_message IS NULL "
    "AND error_retryable IS NULL AND finished_at IS NULL) "
    "OR (status = 'SUCCEEDED' AND error_category IS NULL AND error_message IS NULL "
    "AND error_retryable IS NULL AND finished_at IS NOT NULL) "
    "OR (status = 'FAILED' AND error_category IS NOT NULL AND error_message IS NOT NULL "
    "AND error_retryable IS NOT NULL AND finished_at IS NOT NULL)"
)
_NEW_OUTCOME = (
    "(status = 'QUEUED' AND error_category IS NULL AND error_message IS NULL "
    "AND error_retryable IS NULL AND started_at IS NULL AND finished_at IS NULL) "
    "OR (status = 'RUNNING' AND error_category IS NULL AND error_message IS NULL "
    "AND error_retryable IS NULL AND started_at IS NOT NULL AND finished_at IS NULL) "
    "OR (status = 'SUCCEEDED' AND error_category IS NULL AND error_message IS NULL "
    "AND error_retryable IS NULL AND finished_at IS NOT NULL) "
    "OR (status = 'FAILED' AND error_category IS NOT NULL AND error_message IS NOT NULL "
    "AND error_retryable IS NOT NULL AND finished_at IS NOT NULL)"
)


def upgrade() -> None:
    # --- jobs ---
    op.add_column("jobs", sa.Column("idempotency_key", sa.String(length=128), nullable=True))
    op.add_column(
        "jobs",
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="1"),
    )
    op.create_check_constraint("ck_jobs_max_attempts_positive", "jobs", "max_attempts >= 1")
    op.create_index(
        "uq_jobs_organization_id_idempotency_key",
        "jobs",
        ["organization_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.drop_constraint("ck_jobs_status", "jobs", type_="check")
    op.create_check_constraint(
        "ck_jobs_status",
        "jobs",
        "status IN ('PENDING','QUEUED','RUNNING','SUCCEEDED','FAILED')",
    )

    # --- scrape_runs ---
    op.drop_constraint("ck_scrape_runs_outcome_consistency", "scrape_runs", type_="check")
    op.drop_constraint("ck_scrape_runs_status", "scrape_runs", type_="check")
    op.drop_constraint("ck_scrape_runs_error_category", "scrape_runs", type_="check")
    op.alter_column(
        "scrape_runs",
        "started_at",
        existing_type=sa.DateTime(timezone=True),
        nullable=True,
        server_default=None,
    )
    op.create_check_constraint(
        "ck_scrape_runs_status",
        "scrape_runs",
        "status IN ('QUEUED','RUNNING','SUCCEEDED','FAILED')",
    )
    op.create_check_constraint(
        "ck_scrape_runs_error_category",
        "scrape_runs",
        _error_category_check(_NEW_ERROR_CATEGORIES),
    )
    op.create_check_constraint("ck_scrape_runs_outcome_consistency", "scrape_runs", _NEW_OUTCOME)


def downgrade() -> None:
    bind = op.get_bind()
    blocking = bind.execute(
        sa.text(
            "SELECT "
            "(SELECT count(*) FROM jobs WHERE status = 'QUEUED') AS queued_jobs, "
            "(SELECT count(*) FROM scrape_runs WHERE status = 'QUEUED') AS queued_runs, "
            "(SELECT count(*) FROM scrape_runs WHERE error_category = 'INTERNAL_ERROR') AS internal, "
            "(SELECT count(*) FROM scrape_runs WHERE started_at IS NULL) AS no_start"
        )
    ).one()
    if any(blocking):
        raise RuntimeError(
            "Cannot downgrade 0005: rows exist that the 0004 schema cannot represent "
            f"(queued_jobs={blocking[0]}, queued_runs={blocking[1]}, "
            f"internal_error_runs={blocking[2]}, runs_without_started_at={blocking[3]}). "
            "Resolve or archive them first; this migration will not delete history."
        )

    op.drop_constraint("ck_scrape_runs_outcome_consistency", "scrape_runs", type_="check")
    op.drop_constraint("ck_scrape_runs_error_category", "scrape_runs", type_="check")
    op.drop_constraint("ck_scrape_runs_status", "scrape_runs", type_="check")
    op.alter_column(
        "scrape_runs",
        "started_at",
        existing_type=sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
    )
    op.create_check_constraint(
        "ck_scrape_runs_status", "scrape_runs", "status IN ('RUNNING','SUCCEEDED','FAILED')"
    )
    op.create_check_constraint(
        "ck_scrape_runs_error_category",
        "scrape_runs",
        _error_category_check(_OLD_ERROR_CATEGORIES),
    )
    op.create_check_constraint("ck_scrape_runs_outcome_consistency", "scrape_runs", _OLD_OUTCOME)

    op.drop_constraint("ck_jobs_status", "jobs", type_="check")
    op.create_check_constraint(
        "ck_jobs_status", "jobs", "status IN ('PENDING','RUNNING','SUCCEEDED','FAILED')"
    )
    op.drop_index("uq_jobs_organization_id_idempotency_key", table_name="jobs")
    op.drop_constraint("ck_jobs_max_attempts_positive", "jobs", type_="check")
    op.drop_column("jobs", "max_attempts")
    op.drop_column("jobs", "idempotency_key")
