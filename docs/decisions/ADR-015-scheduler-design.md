# ADR-015: Scheduler Design (Phase 6)

## Status

Accepted (Phase 6). Decisions D1-D3 and the small defaults below were
approved before implementation. Stage 1 (this change) only adds the
`schedules` table; later stages implement the rest.

## Context

A `Job` is ONE requested execution of a scraper (ADR-010), not the
recurring definition the master prompt sketches (`jobs.schedule`,
`jobs.timezone`). `dispatch_job` lives in `apps/api` (idempotent through
`Idempotency-Key`, ADR-012). ADR-008 and ADR-011 forbid the API and the
worker/scheduler from importing each other. Several scheduler instances
may run at once (Section 31/55) and must never double-fire.

## Decision

### D1: a `schedules` table

`schedules` (scraper_id, cron_expression, IANA timezone, enabled,
misfire_policy, misfire_grace_seconds, next_run_at, last_run_at) holds the
recurring definition. `Job` is unchanged. Firing a schedule creates one
Job through the same pipeline as a manual run (Section 25).
`next_run_at` is UTC and the only value polled, via the partial index
`ix_schedules_due` (enabled rows only).

### D2: scheduler-owned thin DB layer

Following ADR-011, `apps/scheduler` owns a small SQLAlchemy Core layer and
inserts the job and run rows with SQL equivalent to `dispatch_job`. It
imports neither `app.*` nor `worker.*`. A drift test (the only place both
sides are imported) compares the scheduler's table declarations with the
API models and the dispatch row shape. Rejected: moving `dispatch_job` to
`packages/` (large refactor of Phase 1-5 code); calling the API over HTTP
(puts the API in the scheduler's hot path).

### D3: duplicate prevention in two layers

1. Claim: `SELECT ... WHERE enabled AND next_run_at <= now() FOR UPDATE
   SKIP LOCKED`, then advance `next_run_at` in the SAME transaction that
   inserts the job. Concurrent instances skip rows another instance holds.
2. Backstop: the job's idempotency key is deterministic,
   `sched:{schedule_id}:{fire_time_utc_iso}`, so even a bug in layer 1
   hits the existing unique index `(organization_id, idempotency_key)`.

No leader election and no Redis lock: PostgreSQL is already the source of
truth, and a crashed scheduler holds no lock beyond its transaction.

### Defaults

- `croniter` for cron parsing, stdlib `zoneinfo` for timezones.
- DST: a wall-clock time that does not exist (spring forward) fires at the
  next valid instant; an ambiguous time (fall back) fires once.
- Misfire: `SKIP` (default) drops missed fire times; `RUN_ONCE` runs at most
  one catch-up for the missed fires, only if the latest missed fire is
  within `misfire_grace_seconds` (default 3600). No backfill flood.
- The scheduler triggers the ADR-013 sweeper periodically with Celery
  `send_task` to the maintenance queue.

## Alternatives

- Reuse `jobs` as the schedule: breaks ADR-010 and every consumer of `Job`.
- Celery beat: schedule state lives in a file or Redis, not tenant-scoped
  rows; no per-organization CRUD, no auditable `next_run_at`.
- Redis lock / leader election: extra failure modes for no gain over row locks.

## Consequences

- One new table and migration (0007); no change to existing tables yet.
  Lineage (`jobs.schedule_id`) is added with dispatch in stage 3.
- A second small DB layer exists and is protected only by a drift test.
- Schedule CRUD (RBAC, tenant scope, audit) arrives in stage 5; until then
  schedules can only be created directly in the database.

## Stage 3 notes (claim and dispatch)

- Schedules are claimed ONE per transaction (`LIMIT 1 ... FOR UPDATE OF
  schedules SKIP LOCKED`), not a batch: short lock times and a failure only
  rolls back one schedule. Each processed schedule leaves the due set
  (`next_run_at` advanced beyond `now`, or NULL), so a tick always terminates.
- `jobs.schedule_id` (migration 0008, nullable, `ON DELETE SET NULL`) records
  lineage; NULL means a manual run. Deleting a schedule keeps its job history.
- Skipped fires (misfire, inactive scraper, no enabled targets, duplicate)
  still advance the schedule and set `last_run_at`; they are logged with an
  outcome. A schedule with an invalid cron/timezone/tenant chain gets
  `next_run_at = NULL` (it stops firing, loudly logged) instead of looping.
- Publishing to the broker happens after commit (ADR-012); a broker outage
  leaves runs QUEUED and the ADR-013 sweeper republishes them.
- The claim compares `next_run_at` with the scheduler's own clock; instances
  with skewed clocks only shift timing, not duplication (layers 1 and 2 do
  not depend on clocks).
- Known gap: scheduled jobs write no `audit_logs` row (system actor).

## Stage 4 notes (process)

- The loop (`scheduler/loop.py`) is dependency-injected and unit-tested
  without a database or broker. A failing tick is logged and survived; the
  heartbeat is refreshed only after a tick that reached the database, so a
  persistent failure turns the container unhealthy (file heartbeat checked by
  `python -m scheduler.healthcheck`; no open port).
- Run ids are published after commit; broker failure leaves runs QUEUED for
  the ADR-013 sweeper. The sweeper is triggered every
  `SWEEPER_INTERVAL_SECONDS` through a Celery task on the maintenance queue.
  Every instance triggers it, which is harmless because the sweeper claims
  rows with compare-and-swap.
- `POLL_INTERVAL_SECONDS` is capped below the on-time tolerance of
  `decide_due` (120 s) so normal polling lag is never treated as a misfire.
- Graceful shutdown: SIGTERM/SIGINT finish the current iteration (each
  dispatch transaction is short), dispose the engine and exit; compose gives
  30 s.

## Stage 5 notes (schedule API)

- Routes: `POST/GET /scrapers/{id}/schedules`, `GET /schedules?organization_id=`,
  `GET/PATCH/DELETE /schedules/{id}`, `POST /schedules/{id}/pause|resume`.
- Roles: create, update and delete need MANAGER (defining what runs and when,
  like targets); pause/resume need OPERATOR (like a manual execute); reads
  need VIEWER. Non-members and unknown ids both get 404 (ADR-004).
  `organization_id` and `project_id` come from the verified scraper, never from
  the request body.
- Validation uses `packages.scheduling` (the scheduler's own code): 5-field
  cron, IANA timezone, and the expression must have a future occurrence (else
  422). Misfire grace is capped at 7 days.
- `next_run_at` handling: set on create when enabled; recomputed from "now" on a
  cron/timezone change and on resume (the paused period is never caught up);
  NULL while paused. PATCH writes only the changed columns, so it never
  overwrites `next_run_at`/`last_run_at` the scheduler advanced concurrently.
  `enabled` is changed only through pause/resume.
- Limits: at most 20 schedules per scraper (soft cap; two concurrent creates can
  overshoot by one). Scheduling an ARCHIVED scraper is 409. A schedule for a
  scraper that later becomes inactive stays and fires are skipped by the
  scheduler (`SKIPPED_SCRAPER_INACTIVE`).
- Audit: `SCHEDULE_CREATED/UPDATED/PAUSED/RESUMED/DELETED` with user,
  organization and scraper id. No-op pause/resume/patch writes no row.
  Scheduled JOBS still write no audit row (system actor, stage 3 gap).
- Not done: no minimum interval beyond cron's one minute; schedules cannot be
  moved between scrapers; no per-organization schedule quota.

## Stage 6 notes (high availability, Section 55)

- Locking: no leader election and no external lock. Coordination is the row
  lock taken by `FOR UPDATE SKIP LOCKED` inside one short transaction per
  schedule; the lock disappears with the transaction.
- Failover: when an instance dies mid-transaction, PostgreSQL rolls back, the
  schedule remains due, and another instance claims it on its next poll. With
  one instance, fires wait and are then treated as missed.
- Missed jobs: per-schedule `SKIP` or `RUN_ONCE` within a grace window; never
  a backfill.
- Duplicate prevention: the claim, plus the deterministic idempotency key and
  its unique index as a backstop.
- The sweeper trigger depends on at least one running scheduler.
- Verified at the database level with concurrent engines; a multi-container
  run is documented as an exercise in `docs/operations/README.md` and is
  UNVERIFIED. Evidence: `PHASE_6_REPORT.md`.
