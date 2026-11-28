# Phase 5b Report — Dispatch, queue routing, scrape task

Branch base: `main` after 5a. Delivered as a delta zip.

## Verification status (honest)

| Check | Status |
|---|---|
| ruff check / format (authoring sandbox) | PASS (executed) |
| `py_compile` of all new/changed files | PASS (executed) |
| mypy | UNVERIFIED — run locally/CI |
| Migration 0005 up/down/up, `alembic check` | UNVERIFIED — run locally/CI |
| Unit tests (replay of 0004→0005 vs models, drift, publisher) | UNVERIFIED — run locally/CI |
| Integration tests (dispatch, execute_run) on real Postgres | UNVERIFIED — run locally/CI |
| E2E through real Celery worker + Redis | UNVERIFIED — run locally/CI |
| Time limits / SoftTimeLimitExceeded under prefork | UNVERIFIED (solo pool in tests) |
| Docker image builds (API now has celery; worker has sqlalchemy) | UNVERIFIED — CI docker-build |

The authoring sandbox has no network, SQLAlchemy or Postgres. Nothing
above marked UNVERIFIED may be read as passing.

## What changed

- **Migration 0005** (hand-written): `QUEUED` on jobs/scrape_runs;
  `jobs.idempotency_key` + partial unique index; `jobs.max_attempts`;
  `scrape_runs.started_at` nullable (no default); new outcome CHECK;
  `INTERNAL_ERROR` category. Downgrade refuses if unrepresentable rows exist.
- **Models/services:** Job/ScrapeRun updated; state machines gain QUEUED;
  `finalize_job`/`derive_job_status` treat QUEUED as unfinished.
- **API:** `dispatch_service.dispatch_job`, `job_publisher.publish_runs`
  (`celery[redis]` added to the `api` group).
- **Worker:** `worker/db/writes.py` (CAS claim, record outcome, finalize),
  `worker/tasks/scrape.py` (`scrape_target(run_id)`), `worker/core/dispatch.py`,
  Celery config: six queues, routing, acks_late, reject_on_worker_lost,
  prefetch 1, visibility_timeout 3600, soft/hard limits 330/360.
- **Docs:** ADR-012; updates to ADR-011 and the execution contract.

## Plan adjustments (please confirm)

1. `INTERNAL_ERROR` pulled from 5c into 0005 (5b must record unexpected exceptions).
2. `celery[redis]` added to the API dependency group — **run `uv lock`**.
3. `kombu.*` added to the mypy `ignore_missing_imports` override (queue declaration).
4. Soft/hard limits are 330/360 s (max configurable timeout is 300 s).

## Tests added

- `apps/api/tests/unit/test_execution_history.py`: recorder now replays 0004→0005
  (columns, nullability, CHECK text, FKs, indexes incl. partial/unique, uniques).
- `apps/api/tests/unit/test_dispatch_constants_drift.py`: queue/task names, Celery
  config, status literals, header allowlist/caps, `derive_job_status` equivalence, publisher.
- `apps/api/tests/integration/test_dispatch_db.py`: fan-out, disabled targets skipped,
  cross-tenant/missing scraper identical, inactive scraper, zero targets, idempotency
  (same/different scraper, per-org scope, concurrent race, DB partial unique).
- `apps/worker/tests/tasks/test_scrape_task_db.py`: success/failure recording, redelivery
  no-op, 5 concurrent deliveries execute once, partial fan-out not finalized,
  INTERNAL_ERROR without leaking exception text, unknown engine, scraper disabled after
  dispatch, unknown run id.
- `apps/worker/tests/tasks/test_scrape_celery_e2e.py`: real Celery worker + Redis.

Engines are scripted fakes (SSRF blocks loopback; §79). HTTP engine behaviour is not claimed tested here.

## Known gaps (tracked)

- Publish-after-commit failure leaves runs QUEUED (sweeper: 5c/Phase 6).
- Hard-killed worker leaves a RUNNING row (stale reclaim: 5c).
- No retry yet: a retryable failure fails the job (5c). `max_attempts` stored, unused.
- No endpoints / RBAC / `JOB_TRIGGERED` audit (5d). Cancellation deferred.
- 5a's CI docker-build result for the worker image was never shown to me.

## Run locally

```
export DATABASE_URL=postgresql+asyncpg://platform:platform@localhost:55432/platform_test
export REDIS_URL=redis://localhost:56379/0
uv lock && uv sync --all-groups
uv run ruff check . && uv run ruff format --check .
uv run mypy apps/
uv run alembic -c migrations/alembic.ini upgrade head
uv run alembic -c migrations/alembic.ini downgrade -1 && uv run alembic -c migrations/alembic.ini upgrade head
uv run alembic -c migrations/alembic.ini check
uv run pytest -q
```
