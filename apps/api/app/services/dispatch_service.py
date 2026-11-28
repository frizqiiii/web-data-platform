"""Job dispatch (Phase 5b, ADR-012).

Creates ONE QUEUED job plus one QUEUED attempt-1 `scrape_runs` row per
ENABLED target of an ACTIVE scraper, in the caller's transaction. It
does not commit and does not publish: the caller commits first and then
hands the run ids to `job_publisher.publish_runs`, so a message can
never reference a row that is not committed yet.

Tenant rule (ADR-004): the scraper is looked up through its project's
organization; another tenant's scraper is `ScraperNotFound`, identical
to a missing one (404-not-403).

Idempotency (D6): an optional client key, unique per organization. Same
key + same scraper returns the existing job (`created=False`, nothing
to publish); same key + different scraper is `IdempotencyConflict`.
"""

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.job import Job, JobStatus
from app.models.project import Project
from app.models.scrape_run import MAX_URL_LENGTH, ScrapeRun, ScrapeRunStatus
from app.models.scraper import Scraper, ScraperStatus
from app.models.target import Target

MAX_IDEMPOTENCY_KEY_LENGTH = 128


class DispatchError(Exception):
    pass


class ScraperNotFound(DispatchError):
    pass


class ScraperNotActive(DispatchError):
    pass


class NoEnabledTargets(DispatchError):
    pass


class IdempotencyConflict(DispatchError):
    pass


class InvalidIdempotencyKey(DispatchError):
    pass


@dataclass(frozen=True)
class DispatchResult:
    job: Job
    run_ids: list[uuid.UUID]
    created: bool  # False: an existing job was returned for this idempotency key


async def _find_by_key(db: AsyncSession, organization_id: uuid.UUID, key: str) -> Job | None:
    job: Job | None = await db.scalar(
        select(Job).where(Job.organization_id == organization_id, Job.idempotency_key == key)
    )
    return job


async def _attempt_one_run_ids(db: AsyncSession, job: Job) -> list[uuid.UUID]:
    rows = await db.scalars(
        select(ScrapeRun.id)
        .where(
            ScrapeRun.job_id == job.id,
            ScrapeRun.organization_id == job.organization_id,
            ScrapeRun.attempt_number == 1,
        )
        .order_by(ScrapeRun.created_at, ScrapeRun.id)
    )
    return list(rows.all())


async def dispatch_job(
    db: AsyncSession,
    *,
    organization_id: uuid.UUID,
    scraper_id: uuid.UUID,
    requested_by: uuid.UUID | None,
    max_attempts: int,
    idempotency_key: str | None = None,
) -> DispatchResult:
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    if idempotency_key is not None and not (0 < len(idempotency_key) <= MAX_IDEMPOTENCY_KEY_LENGTH):
        raise InvalidIdempotencyKey("Idempotency-Key must be 1..128 characters")

    scraper = await db.scalar(
        select(Scraper)
        .join(Project, Project.id == Scraper.project_id)
        .where(Scraper.id == scraper_id, Project.organization_id == organization_id)
    )
    if scraper is None:
        raise ScraperNotFound(str(scraper_id))

    if idempotency_key is not None:
        existing = await _find_by_key(db, organization_id, idempotency_key)
        if existing is not None:
            if existing.scraper_id != scraper.id:
                raise IdempotencyConflict("Idempotency-Key was used for a different scraper")
            return DispatchResult(
                job=existing, run_ids=await _attempt_one_run_ids(db, existing), created=False
            )

    if scraper.status != ScraperStatus.ACTIVE.value:
        raise ScraperNotActive(str(scraper_id))

    targets = list(
        (
            await db.scalars(
                select(Target)
                .where(Target.scraper_id == scraper.id, Target.enabled.is_(True))
                .order_by(Target.priority.desc(), Target.created_at, Target.id)
            )
        ).all()
    )
    if not targets:
        raise NoEnabledTargets(str(scraper_id))

    job = Job(
        id=uuid.uuid4(),
        organization_id=organization_id,
        project_id=scraper.project_id,
        scraper_id=scraper.id,
        scraper_version=scraper.version,
        status=JobStatus.QUEUED.value,
        requested_by=requested_by,
        idempotency_key=idempotency_key,
        max_attempts=max_attempts,
    )
    runs = [
        ScrapeRun(
            id=uuid.uuid4(),
            job_id=job.id,
            organization_id=organization_id,
            target_id=t.id,
            target_url=t.url[:MAX_URL_LENGTH],
            attempt_number=1,
            status=ScrapeRunStatus.QUEUED.value,
            engine=scraper.engine,
        )
        for t in targets
    ]
    try:
        # SAVEPOINT: a concurrent request with the same key loses the
        # unique index race here without poisoning the caller's transaction.
        async with db.begin_nested():
            db.add(job)
            await db.flush()
            db.add_all(runs)
            await db.flush()
    except IntegrityError:
        if idempotency_key is None:
            raise
        winner = await _find_by_key(db, organization_id, idempotency_key)
        if winner is None:
            raise
        if winner.scraper_id != scraper.id:
            raise IdempotencyConflict("Idempotency-Key was used for a different scraper") from None
        return DispatchResult(
            job=winner, run_ids=await _attempt_one_run_ids(db, winner), created=False
        )
    return DispatchResult(job=job, run_ids=[r.id for r in runs], created=True)
