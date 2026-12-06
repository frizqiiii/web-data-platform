"""Execution endpoints (Phase 5d, ADR-014).

    POST /scrapers/{id}/execute      OPERATOR+, CSRF, optional Idempotency-Key
    GET  /jobs?organization_id=...   VIEWER+, filters scraper_id/status
    GET  /jobs/{id}                  VIEWER+
    GET  /jobs/{id}/runs             VIEWER+
    GET  /runs/{id}                  VIEWER+

Dispatch commits first and publishes after (ADR-012): a broker outage
never rolls back a job. Undelivered runs stay QUEUED and are recovered
by the sweeper (ADR-013), reported to the caller as `undelivered_runs`.
"""

import asyncio
import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from app.api.deps import (
    get_current_user,
    get_task_sender,
    require_csrf,
    require_job,
    require_membership,
    require_run,
    require_scraper_role,
)
from app.core.config import get_settings
from app.core.database import get_db
from app.models.job import Job, JobStatus
from app.models.organization_member import OrganizationMember, OrgRole
from app.models.scrape_run import ScrapeRun
from app.models.scraper import Scraper
from app.models.user import User
from app.schemas.execution import ExecuteResponse, JobResponse, RunErrorResponse, RunResponse
from app.services.audit_service import record_audit_event
from app.services.dispatch_service import (
    IdempotencyConflict,
    InvalidIdempotencyKey,
    NoEnabledTargets,
    ScraperNotActive,
    ScraperNotFound,
    dispatch_job,
)
from app.services.execution_history_service import (
    MAX_LIST_LIMIT,
    list_jobs_for_organization,
    list_runs_for_job,
)
from app.services.job_publisher import TaskSender, publish_runs

scraper_execute_router = APIRouter(prefix="/scrapers/{scraper_id}", tags=["executions"])
jobs_router = APIRouter(prefix="/jobs", tags=["executions"])
runs_router = APIRouter(prefix="/runs", tags=["executions"])
logger = get_logger()


def _job_fields(job: Job) -> dict:
    return {
        "id": str(job.id),
        "scraper_id": str(job.scraper_id),
        "project_id": str(job.project_id),
        "scraper_version": job.scraper_version,
        "status": job.status,
        "max_attempts": job.max_attempts,
        "requested_by": str(job.requested_by) if job.requested_by else None,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "created_at": job.created_at,
    }


def _job_response(job: Job) -> JobResponse:
    return JobResponse(**_job_fields(job))


def _run_response(run: ScrapeRun) -> RunResponse:
    # Explicit allow-list: safe_response_headers and anything dead-letter
    # related are intentionally never exposed (F4).
    error = None
    if run.error_category is not None:
        error = RunErrorResponse(
            category=run.error_category,
            message=run.error_message or "",
            retryable=bool(run.error_retryable),
        )
    return RunResponse(
        id=str(run.id),
        job_id=str(run.job_id),
        target_id=str(run.target_id) if run.target_id else None,
        target_url=run.target_url,
        attempt_number=run.attempt_number,
        status=run.status,
        engine=run.engine,
        final_url=run.final_url,
        http_status=run.http_status,
        content_type=run.content_type,
        response_size_bytes=run.response_size_bytes,
        duration_ms=run.duration_ms,
        error=error,
        not_before=run.not_before,
        started_at=run.started_at,
        finished_at=run.finished_at,
        created_at=run.created_at,
    )


@scraper_execute_router.post(
    "/execute",
    response_model=ExecuteResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_csrf)],
)
async def execute_scraper(
    request: Request,
    response: Response,
    scraper: Scraper = Depends(require_scraper_role(OrgRole.OPERATOR.value)),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    sender: TaskSender = Depends(get_task_sender),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> ExecuteResponse:
    organization_id = scraper.project.organization_id
    try:
        result = await dispatch_job(
            db,
            organization_id=organization_id,
            scraper_id=scraper.id,
            requested_by=current_user.id,
            max_attempts=get_settings().job_default_max_attempts,
            idempotency_key=idempotency_key,
        )
    except InvalidIdempotencyKey as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except ScraperNotFound as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Scraper not found") from exc
    except (ScraperNotActive, NoEnabledTargets, IdempotencyConflict) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc

    job = result.job
    run_ids = [str(r) for r in result.run_ids]

    if not result.created:
        # Idempotent replay: nothing new was written and nothing is
        # republished (F3).
        response.status_code = status.HTTP_200_OK
        return ExecuteResponse(
            **_job_fields(job), run_ids=run_ids, undelivered_runs=0, idempotent_replay=True
        )

    # JOB_TRIGGERED is written in the same transaction as the job. The
    # raw Idempotency-Key is never stored in audit metadata.
    await record_audit_event(
        db,
        action="JOB_TRIGGERED",
        user_id=current_user.id,
        organization_id=organization_id,
        resource_type="job",
        resource_id=str(job.id),
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        metadata={
            "scraper_id": str(scraper.id),
            "run_count": len(run_ids),
            "idempotent": idempotency_key is not None,
        },
    )
    body = _job_fields(job)
    await db.commit()

    # Publish AFTER commit; publish_runs never raises on broker failure.
    # The send is blocking, so keep it off the event loop.
    published = await asyncio.to_thread(publish_runs, result.run_ids, sender=sender)
    undelivered = len(published.failed)
    if undelivered:
        logger.error(
            "execute_publish_failed",
            job_id=str(job.id),
            undelivered=undelivered,
        )
    return ExecuteResponse(
        **body, run_ids=run_ids, undelivered_runs=undelivered, idempotent_replay=False
    )


@jobs_router.get("", response_model=list[JobResponse])
async def list_jobs(
    organization_id: uuid.UUID,
    scraper_id: uuid.UUID | None = None,
    job_status: Annotated[JobStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    _membership: OrganizationMember = Depends(require_membership),
    db: AsyncSession = Depends(get_db),
) -> list[JobResponse]:
    # require_membership: 404 for non-members; VIEWER is the lowest role.
    jobs = await list_jobs_for_organization(
        db,
        organization_id=organization_id,
        scraper_id=scraper_id,
        status=job_status.value if job_status else None,
        limit=limit,
        offset=offset,
    )
    return [_job_response(j) for j in jobs]


@jobs_router.get("/{job_id}", response_model=JobResponse)
async def get_job_endpoint(job: Job = Depends(require_job)) -> JobResponse:
    return _job_response(job)


@jobs_router.get("/{job_id}/runs", response_model=list[RunResponse])
async def list_job_runs(
    job: Job = Depends(require_job),
    db: AsyncSession = Depends(get_db),
) -> list[RunResponse]:
    runs = await list_runs_for_job(db, organization_id=job.organization_id, job_id=job.id)
    return [_run_response(r) for r in runs]


@runs_router.get("/{run_id}", response_model=RunResponse)
async def get_run_endpoint(run: ScrapeRun = Depends(require_run)) -> RunResponse:
    return _run_response(run)
