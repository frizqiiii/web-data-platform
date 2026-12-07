"""Shared FastAPI dependencies: authentication, CSRF, and RBAC/tenant
enforcement.

This is where the authorization flow required by Decision D/E lives,
in this exact order, for every protected endpoint:

    Authenticated User
    -> Verified Session
    -> Verified Organization Membership
    -> Verified Permission / Role
    -> Verified Resource Ownership
    -> Operation

`organization_id` in a URL path is NEVER trusted for authorization by
itself — `require_membership` below always re-derives the caller's
role from a verified DB lookup keyed by (current_user.id,
organization_id), never from anything the client asserts.
"""

import uuid
from typing import cast

from fastapi import Cookie, Depends, Header, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.csrf import CSRF_HEADER_NAME
from app.core.database import get_db
from app.core.rbac import role_satisfies
from app.core.redis_client import get_redis_client
from app.core.sessions import AsyncKeyValueStore, SessionStore
from app.models.dataset import Dataset
from app.models.job import Job
from app.models.organization_member import OrganizationMember, OrgRole
from app.models.project import Project
from app.models.raw_document import RawDocument
from app.models.schedule import Schedule
from app.models.scrape_run import ScrapeRun
from app.models.scraper import Scraper
from app.models.target import Target
from app.models.user import User, UserStatus
from app.services.job_publisher import TaskSender, get_default_sender
from app.services.organization_service import get_membership

ACCESS_COOKIE_NAME = "session_token"
REFRESH_COOKIE_NAME = "refresh_token"


def get_session_store() -> SessionStore:
    # redis.asyncio.Redis genuinely has async get/set/delete/sadd/
    # smembers/expire methods and behaves correctly for every call
    # SessionStore makes — verified by reading redis-py's source, not
    # by mypy's structural check, which is stricter than necessary
    # here (its stubs model overload/pipeline variants and broader
    # key/value types — e.g. bytes|str|memoryview — that this minimal
    # Protocol deliberately doesn't need to represent, Section 1.6).
    # Found by actually running mypy; this cast is the documented,
    # reviewed alternative to inflating the Protocol to match redis-py's
    # full stub surface for no functional benefit.
    return SessionStore(cast(AsyncKeyValueStore, get_redis_client()))


async def get_current_user(
    session_store: SessionStore = Depends(get_session_store),
    db: AsyncSession = Depends(get_db),
    session_token_cookie: str | None = Cookie(default=None, alias=ACCESS_COOKIE_NAME),
    authorization: str | None = Header(default=None),
) -> User:
    """Resolves the caller from EITHER the httpOnly session cookie
    (browser/dashboard, Decision C) OR a Bearer token (non-browser API
    consumers) — both are the exact same opaque access token under
    the hood, just carried differently."""
    token = session_token_cookie
    if token is None and authorization is not None and authorization.startswith("Bearer "):
        token = authorization.removeprefix("Bearer ").strip()

    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")

    user_id = await session_store.get_user_id_for_access_token(token)
    if user_id is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired session")

    user = await db.get(User, uuid.UUID(user_id))
    if user is None or not user.is_active or user.status != UserStatus.ACTIVE.value:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Account is not active")

    return user


async def require_csrf(
    session_store: SessionStore = Depends(get_session_store),
    session_token_cookie: str | None = Cookie(default=None, alias=ACCESS_COOKIE_NAME),
    csrf_header: str | None = Header(default=None, alias=CSRF_HEADER_NAME),
    csrf_cookie: str | None = Cookie(default=None, alias="csrf_token"),
) -> None:
    """Applied to every state-changing (POST/PATCH/DELETE) endpoint
    reachable via cookie auth. A Bearer-token-only request (no
    session cookie present) is exempt — CSRF is a cookie-specific
    threat (Decision C's rationale)."""
    if session_token_cookie is None:
        return  # Bearer-token API consumer, not a cookie-based browser session

    expected = await session_store.get_csrf_token_for_access_token(session_token_cookie)
    if not expected or not csrf_cookie or not csrf_header:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "CSRF validation failed")
    if csrf_cookie != csrf_header or csrf_cookie != expected:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "CSRF validation failed")


async def require_membership(
    organization_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> OrganizationMember:
    """Step 2-3 of the authorization flow: is the authenticated user
    actually a member of this organization? Returns the verified
    membership row (with its DB-sourced role) — never trust a role
    the client claims to have."""
    membership = await get_membership(db, user_id=current_user.id, organization_id=organization_id)
    if membership is None:
        # 404, not 403: don't reveal whether the org exists to a
        # non-member (Section 12/IDOR mitigation).
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Organization not found")
    return membership


def require_role(minimum_role: str):
    """Dependency factory: require_role(OrgRole.ADMIN.value) etc."""

    async def _check(
        membership: OrganizationMember = Depends(require_membership),
    ) -> OrganizationMember:
        if not role_satisfies(membership.role, minimum_role):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
        return membership

    return _check


# --- Phase 2: project/scraper/target tenant isolation ---
#
# These follow the exact same "404 for non-members, verified role
# check separate from existence check" pattern as require_membership/
# require_role above, but each resource's organization_id is derived
# by walking its ownership chain (scraper -> project -> organization,
# target -> scraper -> project -> organization) rather than being a
# column on the resource itself. Each function is written out in
# full rather than sharing a generic helper: this is security-
# critical code, and three short, independently-readable functions
# are easier to audit correctly than one generic one parameterized
# by "how to get from resource to organization_id".


async def require_project(
    project_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Project:
    project = await db.get(Project, project_id)
    if project is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found")
    membership = await get_membership(
        db, user_id=current_user.id, organization_id=project.organization_id
    )
    if membership is None:
        # Same 404-not-403 IDOR mitigation as require_membership: a
        # non-member gets an identical response whether the project
        # exists or not.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Project not found")
    return project


def require_project_role(minimum_role: str):
    async def _check(
        project: Project = Depends(require_project),
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> Project:
        membership = await get_membership(
            db, user_id=current_user.id, organization_id=project.organization_id
        )
        if membership is None or not role_satisfies(membership.role, minimum_role):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
        return project

    return _check


async def require_scraper(
    scraper_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Scraper:
    # selectinload(Scraper.project): accessing scraper.project.
    # organization_id below without eager-loading it raises
    # MissingGreenlet under the async engine — this exact class of
    # bug was found and fixed once already in Phase 1
    # (organization_service.get_membership); applying the lesson
    # proactively here.
    scraper = await db.scalar(
        select(Scraper).options(selectinload(Scraper.project)).where(Scraper.id == scraper_id)
    )
    if scraper is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Scraper not found")
    membership = await get_membership(
        db, user_id=current_user.id, organization_id=scraper.project.organization_id
    )
    if membership is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Scraper not found")
    return scraper


def require_scraper_role(minimum_role: str):
    async def _check(
        scraper: Scraper = Depends(require_scraper),
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> Scraper:
        membership = await get_membership(
            db, user_id=current_user.id, organization_id=scraper.project.organization_id
        )
        if membership is None or not role_satisfies(membership.role, minimum_role):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
        return scraper

    return _check


async def require_target(
    target_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Target:
    target = await db.scalar(
        select(Target)
        .options(selectinload(Target.scraper).selectinload(Scraper.project))
        .where(Target.id == target_id)
    )
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Target not found")
    membership = await get_membership(
        db, user_id=current_user.id, organization_id=target.scraper.project.organization_id
    )
    if membership is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Target not found")
    return target


def require_target_role(minimum_role: str):
    async def _check(
        target: Target = Depends(require_target),
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> Target:
        membership = await get_membership(
            db,
            user_id=current_user.id,
            organization_id=target.scraper.project.organization_id,
        )
        if membership is None or not role_satisfies(membership.role, minimum_role):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
        return target

    return _check


# --- Phase 5d: execution history (ADR-014) ---------------------------------
# Same 404-not-403 rule as the resource dependencies above: a job or run
# the caller cannot see is indistinguishable from one that does not exist.


async def require_job(
    job_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Job:
    job = await db.scalar(select(Job).where(Job.id == job_id))
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")
    membership = await get_membership(
        db, user_id=current_user.id, organization_id=job.organization_id
    )
    if membership is None or not role_satisfies(membership.role, OrgRole.VIEWER.value):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Job not found")
    return job


async def require_run(
    run_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ScrapeRun:
    run = await db.scalar(select(ScrapeRun).where(ScrapeRun.id == run_id))
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
    membership = await get_membership(
        db, user_id=current_user.id, organization_id=run.organization_id
    )
    if membership is None or not role_satisfies(membership.role, OrgRole.VIEWER.value):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
    return run


# --- Phase 6: schedules (ADR-015) -------------------------------------------
# Same 404-not-403 rule: a schedule of another organization looks exactly
# like one that does not exist. The role is checked after existence and
# membership, so a viewer probing a manager-only route learns nothing new.


async def require_schedule(
    schedule_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Schedule:
    schedule = await db.scalar(select(Schedule).where(Schedule.id == schedule_id))
    if schedule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Schedule not found")
    membership = await get_membership(
        db, user_id=current_user.id, organization_id=schedule.organization_id
    )
    if membership is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Schedule not found")
    return schedule


def require_schedule_role(minimum_role: str):
    async def _check(
        schedule: Schedule = Depends(require_schedule),
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> Schedule:
        membership = await get_membership(
            db, user_id=current_user.id, organization_id=schedule.organization_id
        )
        if membership is None or not role_satisfies(membership.role, minimum_role):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
        return schedule

    return _check


# --- Phase 7: datasets (ADR-016) --------------------------------------------
# Same rule as schedules: unknown id and another organization's dataset are
# both 404; the role is checked only after existence and membership.


async def require_dataset(
    dataset_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> Dataset:
    dataset = await db.scalar(select(Dataset).where(Dataset.id == dataset_id))
    if dataset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Dataset not found")
    membership = await get_membership(
        db, user_id=current_user.id, organization_id=dataset.organization_id
    )
    if membership is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Dataset not found")
    return dataset


def require_dataset_role(minimum_role: str):
    async def _check(
        dataset: Dataset = Depends(require_dataset),
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> Dataset:
        membership = await get_membership(
            db, user_id=current_user.id, organization_id=dataset.organization_id
        )
        if membership is None or not role_satisfies(membership.role, minimum_role):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
        return dataset

    return _check


# --- Phase 8: raw documents (ADR-018) ----------------------------------------
# 404-not-403 again: a document of another organization looks exactly like
# one that does not exist. The role is checked after existence and membership.


async def require_raw_document(
    document_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> RawDocument:
    doc = await db.scalar(select(RawDocument).where(RawDocument.id == document_id))
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Raw document not found")
    membership = await get_membership(
        db, user_id=current_user.id, organization_id=doc.organization_id
    )
    if membership is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Raw document not found")
    return doc


def require_raw_document_role(minimum_role: str):
    async def _check(
        doc: RawDocument = Depends(require_raw_document),
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> RawDocument:
        membership = await get_membership(
            db, user_id=current_user.id, organization_id=doc.organization_id
        )
        if membership is None or not role_satisfies(membership.role, minimum_role):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Insufficient role")
        return doc

    return _check


def get_task_sender() -> TaskSender:
    """Broker publisher for dispatch. A dependency so tests can swap in a
    recording fake instead of a live broker."""
    return get_default_sender()
