"""Schedule endpoints (Phase 6 stage 5, ADR-015).

    POST   /scrapers/{id}/schedules          MANAGER+, CSRF
    GET    /scrapers/{id}/schedules          VIEWER+
    GET    /schedules?organization_id=...    VIEWER+, filters scraper_id/enabled
    GET    /schedules/{id}                   VIEWER+
    PATCH  /schedules/{id}                   MANAGER+, CSRF  (cron/timezone/misfire)
    POST   /schedules/{id}/pause             OPERATOR+, CSRF
    POST   /schedules/{id}/resume            OPERATOR+, CSRF
    DELETE /schedules/{id}                   MANAGER+, CSRF  (jobs keep history)

A schedule the caller cannot see is indistinguishable from one that does
not exist (404, never 403). Defining WHAT runs and WHEN needs MANAGER
(same as targets); toggling an existing schedule needs OPERATOR (same as
a manual execute).
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from app.api.deps import (
    get_current_user,
    require_csrf,
    require_membership,
    require_schedule_role,
    require_scraper_role,
)
from app.core.database import get_db
from app.models.organization_member import OrganizationMember, OrgRole
from app.models.schedule import Schedule
from app.models.scraper import Scraper
from app.models.user import User
from app.schemas.schedule import ScheduleCreate, ScheduleResponse, ScheduleUpdate
from app.services.audit_service import record_audit_event
from app.services.execution_history_service import MAX_LIST_LIMIT
from app.services.schedule_service import (
    InvalidScheduleDefinition,
    ScheduleLimitReached,
    ScraperArchived,
    apply_update,
    create_schedule,
    list_schedules,
    pause,
    resume,
)

scraper_schedules_router = APIRouter(prefix="/scrapers/{scraper_id}/schedules", tags=["schedules"])
router = APIRouter(prefix="/schedules", tags=["schedules"])
logger = get_logger()


def _to_response(s: Schedule) -> ScheduleResponse:
    return ScheduleResponse(
        id=str(s.id),
        organization_id=str(s.organization_id),
        project_id=str(s.project_id),
        scraper_id=str(s.scraper_id),
        cron_expression=s.cron_expression,
        timezone=s.timezone,
        enabled=s.enabled,
        misfire_policy=s.misfire_policy,
        misfire_grace_seconds=s.misfire_grace_seconds,
        next_run_at=s.next_run_at,
        last_run_at=s.last_run_at,
        created_at=s.created_at,
        updated_at=s.updated_at,
    )


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def _audit(
    db: AsyncSession,
    request: Request,
    *,
    action: str,
    user: User,
    schedule: Schedule,
    extra: dict | None = None,
) -> None:
    await record_audit_event(
        db,
        action=action,
        user_id=user.id,
        organization_id=schedule.organization_id,
        resource_type="schedule",
        resource_id=str(schedule.id),
        ip_address=_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        metadata={"scraper_id": str(schedule.scraper_id), **(extra or {})},
    )


@scraper_schedules_router.post(
    "",
    response_model=ScheduleResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def create_schedule_endpoint(
    payload: ScheduleCreate,
    request: Request,
    scraper: Scraper = Depends(require_scraper_role(OrgRole.MANAGER.value)),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ScheduleResponse:
    try:
        schedule = await create_schedule(
            db,
            scraper=scraper,
            organization_id=scraper.project.organization_id,
            created_by=current_user.id,
            cron_expression=payload.cron_expression,
            timezone=payload.timezone,
            enabled=payload.enabled,
            misfire_policy=payload.misfire_policy.value,
            misfire_grace_seconds=payload.misfire_grace_seconds,
        )
    except InvalidScheduleDefinition as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    except (ScraperArchived, ScheduleLimitReached) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc

    await _audit(
        db,
        request,
        action="SCHEDULE_CREATED",
        user=current_user,
        schedule=schedule,
        extra={
            "cron_expression": schedule.cron_expression,
            "timezone": schedule.timezone,
            "enabled": schedule.enabled,
        },
    )
    body = _to_response(schedule)
    await db.commit()
    logger.info("schedule_created", schedule_id=body.id)
    return body


@scraper_schedules_router.get("", response_model=list[ScheduleResponse])
async def list_scraper_schedules(
    scraper: Scraper = Depends(require_scraper_role(OrgRole.VIEWER.value)),
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    db: AsyncSession = Depends(get_db),
) -> list[ScheduleResponse]:
    rows = await list_schedules(
        db,
        organization_id=scraper.project.organization_id,
        scraper_id=scraper.id,
        limit=limit,
        offset=offset,
    )
    return [_to_response(s) for s in rows]


@router.get("", response_model=list[ScheduleResponse])
async def list_organization_schedules(
    organization_id: uuid.UUID,
    scraper_id: uuid.UUID | None = None,
    enabled: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    _membership: OrganizationMember = Depends(require_membership),
    db: AsyncSession = Depends(get_db),
) -> list[ScheduleResponse]:
    rows = await list_schedules(
        db,
        organization_id=organization_id,
        scraper_id=scraper_id,
        enabled=enabled,
        limit=limit,
        offset=offset,
    )
    return [_to_response(s) for s in rows]


@router.get("/{schedule_id}", response_model=ScheduleResponse)
async def get_schedule_endpoint(
    schedule: Schedule = Depends(require_schedule_role(OrgRole.VIEWER.value)),
) -> ScheduleResponse:
    return _to_response(schedule)


@router.patch("/{schedule_id}", response_model=ScheduleResponse)
async def update_schedule_endpoint(
    payload: ScheduleUpdate,
    request: Request,
    schedule: Schedule = Depends(require_schedule_role(OrgRole.MANAGER.value)),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _csrf: None = Depends(require_csrf),
) -> ScheduleResponse:
    try:
        changed = apply_update(
            schedule,
            cron_expression=payload.cron_expression,
            timezone=payload.timezone,
            misfire_policy=payload.misfire_policy.value if payload.misfire_policy else None,
            misfire_grace_seconds=payload.misfire_grace_seconds,
        )
    except InvalidScheduleDefinition as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    if changed:
        await db.flush()
        await db.refresh(schedule)
        await _audit(
            db,
            request,
            action="SCHEDULE_UPDATED",
            user=current_user,
            schedule=schedule,
            extra={"changed": changed},
        )
    body = _to_response(schedule)
    await db.commit()
    return body


@router.post(
    "/{schedule_id}/pause",
    response_model=ScheduleResponse,
    dependencies=[Depends(require_csrf)],
)
async def pause_schedule_endpoint(
    request: Request,
    schedule: Schedule = Depends(require_schedule_role(OrgRole.OPERATOR.value)),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ScheduleResponse:
    if pause(schedule):
        await db.flush()
        await db.refresh(schedule)
        await _audit(db, request, action="SCHEDULE_PAUSED", user=current_user, schedule=schedule)
    body = _to_response(schedule)
    await db.commit()
    return body


@router.post(
    "/{schedule_id}/resume",
    response_model=ScheduleResponse,
    dependencies=[Depends(require_csrf)],
)
async def resume_schedule_endpoint(
    request: Request,
    schedule: Schedule = Depends(require_schedule_role(OrgRole.OPERATOR.value)),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ScheduleResponse:
    try:
        changed = resume(schedule)
    except InvalidScheduleDefinition as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    if changed:
        await db.flush()
        await db.refresh(schedule)
        await _audit(db, request, action="SCHEDULE_RESUMED", user=current_user, schedule=schedule)
    body = _to_response(schedule)
    await db.commit()
    return body


@router.delete(
    "/{schedule_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_schedule_endpoint(
    request: Request,
    schedule: Schedule = Depends(require_schedule_role(OrgRole.MANAGER.value)),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Hard delete. Jobs this schedule created keep their history
    (`jobs.schedule_id` is ON DELETE SET NULL, migration 0008); the audit
    row records who deleted it."""
    await _audit(
        db,
        request,
        action="SCHEDULE_DELETED",
        user=current_user,
        schedule=schedule,
        extra={"cron_expression": schedule.cron_expression, "timezone": schedule.timezone},
    )
    await db.delete(schedule)
    await db.commit()
