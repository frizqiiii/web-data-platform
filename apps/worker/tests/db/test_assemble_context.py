"""Unit tests for the pure half of the ExecutionContext builder.

`assemble_context` takes the joined row dict that `fetch_context_row`
produces, so every validation rule is testable without a database.
The database half is covered by test_context_builder_db.py.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from worker.core.execution import ExecutionContext
from worker.db.context_builder import (
    DEFAULT_TIMEOUT_SECONDS,
    ContextInconsistent,
    ScraperNotActive,
    ScraperVersionMismatch,
    TargetUnavailable,
    assemble_context,
)

_CREATED = datetime(2026, 1, 1, tzinfo=UTC)


def _row(**overrides: Any) -> dict[str, Any]:
    org, project, scraper, target = (uuid.uuid4() for _ in range(4))
    row: dict[str, Any] = {
        "run_id": uuid.uuid4(),
        "run_organization_id": org,
        "run_job_id": uuid.uuid4(),
        "run_target_id": target,
        "run_target_url": "https://example.com/a",
        "run_engine": "HTTP",
        "job_organization_id": org,
        "job_project_id": project,
        "job_scraper_id": scraper,
        "job_scraper_version": 3,
        "job_created_at": _CREATED,
        "scraper_project_id": project,
        "scraper_engine": "HTTP",
        "scraper_configuration": {"timeout_seconds": 45, "max_redirects": 2},
        "scraper_credential_reference": None,
        "scraper_status": "ACTIVE",
        "scraper_version": 3,
        "project_organization_id": org,
        "target_scraper_id": scraper,
        "target_enabled": True,
    }
    row.update(overrides)
    return row


def test_builds_context_from_row() -> None:
    row = _row(scraper_credential_reference="vault/creds-1")
    ctx = assemble_context(row)
    assert isinstance(ctx, ExecutionContext)
    assert ctx.execution_id == row["run_id"]
    assert ctx.organization_id == row["run_organization_id"]
    assert ctx.project_id == row["job_project_id"]
    assert ctx.scraper_id == row["job_scraper_id"]
    assert ctx.target_id == row["run_target_id"]
    assert ctx.scraper_version == 3
    assert ctx.engine == "HTTP"
    assert ctx.configuration == {"timeout_seconds": 45, "max_redirects": 2}
    assert ctx.url == "https://example.com/a"
    assert ctx.requested_at == _CREATED
    assert ctx.timeout_seconds == 45
    assert ctx.credential_reference == "vault/creds-1"


def test_context_configuration_is_a_copy() -> None:
    row = _row()
    ctx = assemble_context(row)
    ctx.configuration["timeout_seconds"] = 1
    assert row["scraper_configuration"]["timeout_seconds"] == 45


@pytest.mark.parametrize("engine", ["HTTP", "BROWSER", "SCRAPY"])
def test_empty_configuration_uses_engine_default_timeout(engine: str) -> None:
    ctx = assemble_context(_row(run_engine=engine, scraper_engine=engine, scraper_configuration={}))
    assert ctx.timeout_seconds == DEFAULT_TIMEOUT_SECONDS[engine]


@pytest.mark.parametrize("bad", [0, 301, -5, "30", 1.5, True, None])
def test_invalid_timeout_is_rejected(bad: Any) -> None:
    with pytest.raises(ContextInconsistent):
        assemble_context(_row(scraper_configuration={"timeout_seconds": bad}))


@pytest.mark.parametrize(
    "overrides",
    [
        {"job_organization_id": uuid.uuid4()},
        {"project_organization_id": uuid.uuid4()},
        {"scraper_project_id": uuid.uuid4()},
        {"scraper_engine": "BROWSER"},
        {"target_scraper_id": uuid.uuid4()},
    ],
    ids=["job-org", "project-org", "project-chain", "engine", "target-scraper"],
)
def test_tenant_chain_mismatch_is_denied(overrides: dict[str, Any]) -> None:
    with pytest.raises(ContextInconsistent):
        assemble_context(_row(**overrides))


def test_tenant_mismatch_wins_over_availability_checks() -> None:
    # Security first: an inconsistent chain must be reported as such
    # even if the scraper is also inactive.
    with pytest.raises(ContextInconsistent):
        assemble_context(_row(job_organization_id=uuid.uuid4(), scraper_status="DISABLED"))


def test_deleted_target_is_unavailable() -> None:
    with pytest.raises(TargetUnavailable):
        assemble_context(_row(run_target_id=None, target_scraper_id=None, target_enabled=None))


def test_disabled_target_is_unavailable() -> None:
    with pytest.raises(TargetUnavailable):
        assemble_context(_row(target_enabled=False))


@pytest.mark.parametrize("status", ["DRAFT", "DISABLED", "ARCHIVED"])
def test_inactive_scraper_is_refused(status: str) -> None:
    with pytest.raises(ScraperNotActive):
        assemble_context(_row(scraper_status=status))


def test_version_mismatch_is_refused_with_both_versions() -> None:
    with pytest.raises(ScraperVersionMismatch) as info:
        assemble_context(_row(job_scraper_version=3, scraper_version=4))
    assert (info.value.expected, info.value.actual) == (3, 4)
