"""Schedule claim and dispatch (Phase 6, ADR-015 D2 and D3).

One tick claims due schedules ONE AT A TIME, each in its own transaction:

  BEGIN
    SELECT ... FROM schedules WHERE enabled AND next_run_at <= :now
      ORDER BY next_run_at LIMIT 1 FOR UPDATE OF schedules SKIP LOCKED   (layer 1)
    decide (firetime.decide_due)
    INSERT job ... ON CONFLICT (organization_id, idempotency_key) DO NOTHING  (layer 2)
    INSERT one QUEUED attempt-1 run per enabled target
    UPDATE schedules SET next_run_at = <next>, last_run_at = <fire>
  COMMIT

Layer 1: concurrent scheduler instances skip a row another instance holds,
and the row's `next_run_at` is advanced in the same transaction that
inserts the job, so after commit nobody sees it as due again.
Layer 2: the job's idempotency key is `sched:{id}:{fire instant}`, so even
if layer 1 were bypassed the unique index admits one job per fire.

Rows written match `apps/api/app/services/dispatch_service.dispatch_job`
(proved by test_dispatch_equivalence_db.py). The caller publishes the run
ids AFTER commit via `scheduler.publisher.publish_runs` (ADR-012): a
message can never reference an uncommitted row.

Known gap: scheduled jobs write no audit_logs row (system actor; the
audit design for non-user actors arrives with Phase 13).
"""

import uuid
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

import structlog
from sqlalchemy import insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from packages.scheduling.firetime import DueAction, decide_due, idempotency_key
from scheduler.db import tables as t

log = structlog.get_logger("scheduler.dispatch")

DEFAULT_BATCH_SIZE = 50


class Outcome(StrEnum):
    DISPATCHED = "DISPATCHED"
    SKIPPED_MISFIRE = "SKIPPED_MISFIRE"
    SKIPPED_SCRAPER_INACTIVE = "SKIPPED_SCRAPER_INACTIVE"
    SKIPPED_NO_TARGETS = "SKIPPED_NO_TARGETS"
    SKIPPED_DUPLICATE = "SKIPPED_DUPLICATE"
    INVALID_SCHEDULE = "INVALID_SCHEDULE"


@dataclass(frozen=True)
class Dispatched:
    schedule_id: uuid.UUID
    job_id: uuid.UUID
    run_ids: list[uuid.UUID]
    fire_time: datetime
    missed_count: int


@dataclass
class TickResult:
    dispatched: list[Dispatched] = field(default_factory=list)
    outcomes: list[tuple[uuid.UUID, Outcome]] = field(default_factory=list)

    @property
    def run_ids(self) -> list[uuid.UUID]:
        return [rid for d in self.dispatched for rid in d.run_ids]


def _claim_query(now: datetime, only: Collection[uuid.UUID] | None) -> Any:
    query = (
        select(
            t.schedules.c.id,
            t.schedules.c.organization_id,
            t.schedules.c.project_id,
            t.schedules.c.scraper_id,
            t.schedules.c.cron_expression,
            t.schedules.c.timezone,
            t.schedules.c.misfire_policy,
            t.schedules.c.misfire_grace_seconds,
            t.schedules.c.next_run_at,
            t.scrapers.c.project_id.label("scraper_project_id"),
            t.scrapers.c.status.label("scraper_status"),
            t.scrapers.c.version.label("scraper_version"),
            t.scrapers.c.engine.label("scraper_engine"),
            t.projects.c.organization_id.label("project_organization_id"),
        )
        .select_from(
            t.schedules.join(t.scrapers, t.scrapers.c.id == t.schedules.c.scraper_id).join(
                t.projects, t.projects.c.id == t.scrapers.c.project_id
            )
        )
        .where(t.schedules.c.enabled.is_(True), t.schedules.c.next_run_at <= now)
        .order_by(t.schedules.c.next_run_at, t.schedules.c.id)
        .limit(1)
        .with_for_update(of=t.schedules, skip_locked=True)
    )
    if only is not None:
        query = query.where(t.schedules.c.id.in_(list(only)))
    return query


async def _advance(
    conn: AsyncConnection,
    schedule_id: uuid.UUID,
    *,
    next_run_at: datetime | None,
    last_run_at: datetime | None = None,
) -> None:
    values: dict[str, Any] = {"next_run_at": next_run_at}
    if last_run_at is not None:
        values["last_run_at"] = last_run_at
    await conn.execute(update(t.schedules).where(t.schedules.c.id == schedule_id).values(**values))


async def _process(
    conn: AsyncConnection, row: Any, *, now: datetime, max_attempts: int
) -> tuple[Outcome, Dispatched | None]:
    sid: uuid.UUID = row["id"]

    # Tenant chain must agree (ADR-004); a mismatch is corrupt data, never fired.
    if (
        row["scraper_project_id"] != row["project_id"]
        or row["project_organization_id"] != row["organization_id"]
    ):
        log.error("schedule_invalid", schedule_id=str(sid), reason="tenant_chain_mismatch")
        await _advance(conn, sid, next_run_at=None)
        return Outcome.INVALID_SCHEDULE, None

    try:
        decision = decide_due(
            row["cron_expression"],
            row["timezone"],
            next_run_at=row["next_run_at"],
            now=now,
            misfire_policy=row["misfire_policy"],
            misfire_grace_seconds=row["misfire_grace_seconds"],
        )
    except ValueError as exc:  # invalid cron / timezone / policy
        log.error("schedule_invalid", schedule_id=str(sid), reason=str(exc))
        await _advance(conn, sid, next_run_at=None)
        return Outcome.INVALID_SCHEDULE, None

    async def finish(outcome: Outcome) -> tuple[Outcome, None]:
        await _advance(conn, sid, next_run_at=decision.next_run_at, last_run_at=decision.fire_time)
        log.info(
            "schedule_skipped",
            schedule_id=str(sid),
            outcome=str(outcome),
            fire_time=decision.fire_time.isoformat(),
            missed=decision.missed_count,
        )
        return outcome, None

    if decision.action == DueAction.SKIP:
        return await finish(Outcome.SKIPPED_MISFIRE)
    if row["scraper_status"] != t.SCRAPER_STATUS_ACTIVE:
        return await finish(Outcome.SKIPPED_SCRAPER_INACTIVE)

    targets = (
        await conn.execute(
            select(t.targets.c.id, t.targets.c.url)
            .where(t.targets.c.scraper_id == row["scraper_id"], t.targets.c.enabled.is_(True))
            .order_by(t.targets.c.priority.desc(), t.targets.c.created_at, t.targets.c.id)
        )
    ).all()
    if not targets:
        return await finish(Outcome.SKIPPED_NO_TARGETS)

    job_id = uuid.uuid4()
    inserted = (
        await conn.execute(
            pg_insert(t.jobs)
            .values(
                id=job_id,
                organization_id=row["organization_id"],
                project_id=row["project_id"],
                scraper_id=row["scraper_id"],
                scraper_version=row["scraper_version"],
                status=t.JOB_STATUS_QUEUED,
                requested_by=None,
                schedule_id=sid,
                idempotency_key=idempotency_key(sid, decision.fire_time),
                max_attempts=max_attempts,
            )
            .on_conflict_do_nothing(
                index_elements=[t.jobs.c.organization_id, t.jobs.c.idempotency_key],
                index_where=t.jobs.c.idempotency_key.is_not(None),
            )
            .returning(t.jobs.c.id)
        )
    ).scalar_one_or_none()
    if inserted is None:
        # Layer-2 backstop: this fire was already dispatched.
        return await finish(Outcome.SKIPPED_DUPLICATE)

    run_ids = [uuid.uuid4() for _ in targets]
    await conn.execute(
        insert(t.scrape_runs),
        [
            {
                "id": run_id,
                "job_id": job_id,
                "organization_id": row["organization_id"],
                "target_id": target.id,
                "target_url": target.url[: t.MAX_URL_LENGTH],
                "attempt_number": 1,
                "status": t.RUN_STATUS_QUEUED,
                "engine": row["scraper_engine"],
            }
            for run_id, target in zip(run_ids, targets, strict=True)
        ],
    )
    await _advance(conn, sid, next_run_at=decision.next_run_at, last_run_at=decision.fire_time)
    log.info(
        "schedule_dispatched",
        schedule_id=str(sid),
        job_id=str(job_id),
        runs=len(run_ids),
        fire_time=decision.fire_time.isoformat(),
        missed=decision.missed_count,
    )
    return Outcome.DISPATCHED, Dispatched(
        schedule_id=sid,
        job_id=job_id,
        run_ids=run_ids,
        fire_time=decision.fire_time,
        missed_count=decision.missed_count,
    )


async def run_due_schedules(
    engine: AsyncEngine,
    *,
    max_attempts: int,
    now: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    only_schedule_ids: Collection[uuid.UUID] | None = None,
) -> TickResult:
    """Claim and dispatch due schedules (at most `batch_size`).

    `only_schedule_ids` restricts the claim to those schedules (test seam;
    production passes None). Every processed schedule leaves the due set
    (next_run_at advanced beyond `now`, or NULL), so the loop terminates.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    tick_now = (now if now is not None else datetime.now(UTC)).astimezone(UTC)
    result = TickResult()
    for _ in range(batch_size):
        async with engine.begin() as conn:
            row = (await conn.execute(_claim_query(tick_now, only_schedule_ids))).mappings().first()
            if row is None:
                break
            outcome, dispatched = await _process(conn, row, now=tick_now, max_attempts=max_attempts)
        # Recorded only after the transaction committed.
        result.outcomes.append((row["id"], outcome))
        if dispatched is not None:
            result.dispatched.append(dispatched)
    return result


__all__ = ["Dispatched", "Outcome", "TickResult", "run_due_schedules"]
