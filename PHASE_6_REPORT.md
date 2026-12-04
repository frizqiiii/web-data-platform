# Phase 6 Report: Scheduler

Status: **PASS** for the Phase 6 acceptance criterion, with the
`UNVERIFIED` / `PARTIAL` items in sections 10, 12 and 14 stated
explicitly. Open confirmation: the GitHub Actions run on `main` after the
stage 5 merge (see section 10).

## 1. Objective

Master Engineering Prompt, Phase 6: implement cron, timezone, scheduler,
locking, duplicate prevention and missed-execution behaviour.
Acceptance: **multiple scheduler instances must not duplicate a job.**
Design: `docs/decisions/ADR-015-scheduler-design.md`.

## 2. Requirements

Section 31 (cron expressions, timezone support, enabled/disabled,
next-execution calculation, missed-execution handling, duplicate-dispatch
prevention, locking/coordination, observability), Section 32 (UTC
internally, per-schedule timezone), Section 55 (document locking/leader
election, failover, missed jobs, duplicate prevention), and the Phase 5
open gap "sweeper unscheduled until Phase 6".

## 3. Implemented

Delivered in six stages, each its own PR:

1. `schedules` table, `Schedule` model, ADR-015.
2. Pure fire-time logic (`packages/scheduling/firetime.py`): 5-field cron,
   IANA timezone, DST handling, misfire decision.
3. Claim and dispatch (`apps/scheduler/scheduler/dispatch.py`): one
   transaction per schedule, `FOR UPDATE SKIP LOCKED`, deterministic
   idempotency key, publish after commit; `jobs.schedule_id` lineage.
4. Scheduler process: loop, graceful SIGTERM shutdown, heartbeat-file
   health check, sweeper trigger, Docker service.
5. Schedule CRUD API with RBAC, tenant scope, pause/resume and audit.
6. This report, the scheduler runbook, documentation sync.

## 4. Files created

- `docs/decisions/ADR-015-scheduler-design.md`
- `packages/scheduling/{__init__,firetime}.py`
- `apps/scheduler/scheduler/{config,heartbeat,healthcheck,logging,loop,main,dispatch,publisher}.py`
- `apps/scheduler/scheduler/db/{__init__,engine,tables}.py`
- `apps/api/app/models/schedule.py`, `schemas/schedule.py`,
  `services/schedule_service.py`, `modules/schedules/router.py`
- `migrations/versions/0007_phase6_schedules.py`,
  `0008_phase6_job_schedule_lineage.py`
- Tests: `apps/scheduler/tests/` (`test_firetime`, `test_dispatch_db`,
  `test_dispatch_equivalence_db`, `test_publisher`, `test_loop`,
  `test_heartbeat_config`, `test_scheduler_e2e`, `conftest`),
  `apps/api/tests/unit/test_scheduler_db_drift.py`,
  `apps/api/tests/unit/test_schedule_service.py`,
  `apps/api/tests/integration/test_schedule_endpoints.py`
- `PHASE_6_REPORT.md`, `docs/operations/README.md` (scheduler runbook)

## 5. Files modified

- `apps/api/app/models/job.py` (`schedule_id`), `models/__init__.py`,
  `api/deps.py` (`require_schedule`, `require_schedule_role`), `main.py`
- `apps/api/tests/unit/test_execution_history.py` (migration replay through 0008)
- `apps/worker/tests/tasks/test_retry_dlq_db.py` (test isolation, section 10)
- `pyproject.toml` (`croniter`, scheduler dependency group, mypy override,
  `extend-immutable-calls`)
- `infrastructure/docker/Dockerfile.{scheduler,api}`, `docker-compose.yml`,
  `.github/workflows/security.yml`, `.gitignore`
- `README.md`, `docs/architecture/overview.md`, `docs/api/README.md`

## 6. Database changes

- `0007`: table `schedules` (cron, IANA timezone, `enabled`,
  `misfire_policy`, `misfire_grace_seconds`, `next_run_at`, `last_run_at`,
  `created_by`; timestamps are `timestamptz`), partial index `ix_schedules_due`
  (`enabled IS TRUE`), check constraints on misfire policy and grace.
- `0008`: `jobs.schedule_id` (nullable UUID, FK `schedules.id` ON DELETE SET
  NULL, index). NULL means a manual run. The downgrade refuses to run while
  any job references a schedule, to avoid silent data loss (observed and
  expected during validation).
- A unit test replays migrations 0004 to 0008 and compares them with the ORM
  models.

## 7. API changes

All under `/api/v1`. Reads need VIEWER, pause/resume OPERATOR,
create/update/delete MANAGER. Mutations need CSRF. A schedule outside the
caller's organizations behaves like a missing one (404).

| Method | Path |
|---|---|
| POST, GET | `/scrapers/{id}/schedules` |
| GET | `/schedules?organization_id=` (filters `scraper_id`, `enabled`, `limit`, `offset`) |
| GET, PATCH, DELETE | `/schedules/{id}` |
| POST | `/schedules/{id}/pause`, `/schedules/{id}/resume` |

## 8. Tests added

Suite size: 339 at the end of Phase 5, 468 now (+129).

| Area | Module | Notes |
|---|---|---|
| Fire times | `test_firetime.py` | 34 collected: cron, NY/London DST, misfire, catch-up caps, validation |
| Claim/dispatch | `test_dispatch_db.py` | 10 tests on real PostgreSQL, including 8 concurrent engines over 10 schedules |
| Equivalence | `test_dispatch_equivalence_db.py` | scheduled rows equal API `dispatch_job` rows |
| Loop/health | `test_loop.py`, `test_heartbeat_config.py` | 8 + 6 test functions |
| Publisher | `test_publisher.py` | 2 test functions |
| End to end | `test_scheduler_e2e.py` | real Redis broker plus a Celery worker: scheduled job SUCCEEDED, lineage set |
| Drift | `test_scheduler_db_drift.py` | 5 test functions: scheduler tables/constants vs API models |
| API service | `test_schedule_service.py` | 18 collected, no database |
| API endpoints | `test_schedule_endpoints.py` | 34 collected: RBAC matrix, IDOR on every route, CSRF, audit content, pause/resume, delete lineage, limits |

## 9. Tests executed

Locally on Python 3.14 against PostgreSQL 16 and Redis 7 (Docker). CI runs
Python 3.12.

## 10. Verification results

| Check | Result |
|---|---|
| `ruff check`, `ruff format --check` | PASS (190 files) |
| `mypy apps/` | PASS (151 source files) |
| `alembic upgrade head` | PASS |
| `pytest` (full suite) | PASS: 468 passed (stage 5 head, local) |
| CI, stages 1 to 4 | PASS: reported green by the maintainer before each merge |
| CI, stage 5 and `main` afterwards | UNVERIFIED by the report author: the PR was merged by the maintainer; confirm the `main` run |
| Docker: scheduler `healthy`, JSON logs, clean stop (`scheduler_stopped`) | PASS (stage 4 run) |
| Docker: api `healthy`, worker connected to `redis://redis:6379/0` | PASS |
| Docker: several scheduler containers (`--scale`) | UNVERIFIED (not run); covered at database level only |
| Docker: sweeper trigger observed | UNVERIFIED: the verification run lasted about 44 s and the interval is 60 s; unit-tested with a fake sender only |

Fixes found during validation:

- Docker images ran `uv run ...` as a non-root user, which re-synced dev
  dependencies into a root-owned venv (`Permission denied`). The api and
  scheduler now exec `python` / `uvicorn` directly.
- Containers inherited `localhost` URLs from `.env`. `docker-compose.yml` now
  overrides `DATABASE_URL`, `REDIS_URL` and `MINIO_ENDPOINT` with service
  names for api, worker and scheduler. The api and worker read the same
  variables, so they were affected as well.
- `test_retry_dlq_db.py` sweep tests depended on a clean database: `sweep()`
  handles the oldest 100 stale runs per pass, and a long-lived development
  database accumulates more. Fixtures and a helper now isolate each test.
- `docker-compose.override.yml` had been committed by mistake in the stage 3
  PR (a local port mapping, no credentials). It was untracked and ignored in
  stage 4.
- MinIO upstream images are withdrawn (Docker Hub and Quay pulls are denied).
  The `minio` service is behind the `storage` compose profile; the backend
  decision belongs to Phase 8 (ADR). Not a Phase 6 blocker.

## 11. Security findings

- Tenant isolation: every schedule route returns 404 for a non-member
  (tested per route, including identical bodies for "missing" and "foreign").
  `organization_id` and `project_id` come from the verified scraper, never the
  request body (tested).
- Roles: MANAGER defines what runs and when; OPERATOR only pauses/resumes
  (tested matrix, including VIEWER and ANALYST denied).
- Input: cron length 100, 5 fields only, IANA timezone, grace at most 7
  days, at most 20 schedules per scraper (soft cap).
- Audit: schedule mutations write `SCHEDULE_*` rows with user, organization
  and scraper id; metadata contains no secrets (exact content tested).
- The scheduler has the application's database credentials, not a
  least-privilege role (Phase 13).
- Scheduled jobs write no `audit_logs` row (system actor).
- Trigger amplification: 20 schedules at `* * * * *` on one scraper is up to
  20 jobs per minute; there is no per-organization quota or rate limit
  (Phase 13).

## 12. Known limitations

- Observability is structured JSON logs (`scheduler_started`,
  `scheduler_tick`, `schedule_dispatched`, `schedule_skipped`,
  `schedule_invalid`, `scheduler_tick_failed`, `scheduler_publish_incomplete`,
  `scheduler_sweeper_triggered`) plus a heartbeat health check. No metrics or
  tracing (Phase 12).
- The sweeper runs only while at least one scheduler runs. If all schedulers
  are down, retry/DLQ reclamation pauses until one returns.
- `docker-compose.yml` has no `restart` policy for the scheduler; an
  unhealthy container is reported but not restarted until an orchestrator
  exists (Phase 16).
- No leader election by design (ADR-015 D3): every instance polls.
- Catch-up is bounded: `RUN_ONCE` runs at most one job per schedule per
  tick; `SKIP` drops missed fires. Nothing is backfilled.
- Schedules cannot be moved between scrapers; no per-organization schedule
  quota.
- Fire times are verified with an injected clock. A real clock crossing a DST
  transition was not observed.
- Older known gaps remain: browser/Scrapy engines are stubs, no real
  `CredentialProvider`, the example.com integration test depends on a live
  site, no DLQ read endpoint.

## 13. Blockers

None for Phase 6. The MinIO image situation blocks nothing until Phase 8.

## 14. Traceability status

| Requirement | Implementation | Evidence | Status |
|---|---|---|---|
| Cron expressions (§31) | `firetime.validate_cron`, API 422 | `test_firetime`, `test_schedule_endpoints` | PASS (5-field only) |
| Timezone, UTC internally (§31, §32) | `load_timezone`, `timestamptz` columns | DST tests (NY, London), API tests | PASS |
| Enabled/disabled (§31) | `enabled`, pause/resume, partial index | `test_not_due_and_disabled...`, pause/resume tests | PASS |
| Next-execution calculation (§31) | `next_fire_time`; API sets `next_run_at`; scheduler advances it | firetime, dispatch, API tests | PASS |
| Missed-execution handling (§31) | `decide_due`, `SKIP` / `RUN_ONCE` + grace | late-fire and catch-up tests | PASS |
| Duplicate-dispatch prevention (§31) | claim with SKIP LOCKED plus deterministic idempotency key | `test_existing_job_for_the_same_fire...`, concurrent test | PASS |
| Locking/coordination (§31, §55) | `FOR UPDATE SKIP LOCKED`, no leader election | `test_concurrent_scheduler_instances_never_duplicate_a_job` (8 engines, real PostgreSQL) | PASS |
| **Acceptance: instances must not duplicate** | as above | database-level concurrency test; real multi-container run not performed | PASS (database level); Docker multi-instance UNVERIFIED |
| Observability (§31) | JSON logs, heartbeat health check | `test_loop`, Docker run | PARTIAL (no metrics/tracing) |
| Document locking, failover, missed jobs, duplicates (§55) | ADR-015 and `docs/operations/README.md` | documents | PASS |
| Scheduled and manual runs share one pipeline (§25) | same rows as `dispatch_job` | equivalence test, e2e test | PASS |
| Phase 5 gap: sweeper unscheduled | scheduler triggers `reclaim_stale_runs` every `SWEEPER_INTERVAL_SECONDS` | `test_loop` (fake sender) | PARTIAL: real trigger UNVERIFIED |

## 15. Final phase status

**PASS** against the acceptance criterion, verified by tests on real
PostgreSQL and Redis. Not claimed: Docker multi-instance behaviour, an
observed real sweeper trigger, and the post-merge CI run of stage 5. None of
them is needed to meet the acceptance criterion; each is listed so it is not
mistaken for verified.

Per Section 70, the next phase is not started automatically.
