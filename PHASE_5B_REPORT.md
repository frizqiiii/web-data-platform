# Phase 5b Report — Dispatch, queue routing, scrape task

Branch base: `main` after 5a. Delivered as a delta zip.

## Verification status (honest)

Executed by the user locally (Kali, Python 3.14.7, test Postgres on 55432, Redis on 56379), pre-PR:

| Check | Status |
|---|---|
| ruff check / format --check (146 files) | PASS |
| mypy apps/ (114 source files) | PASS (first run found 3 typing errors, fixed, re-run clean) |
| Migration 0005 upgrade / downgrade -1 / upgrade | PASS |
| `alembic check` | PASS ("No new upgrade operations detected") |
| pytest (all, incl. dispatch/task integration and real Celery+Redis e2e) | PASS, 274 passed (was 227 before 5b) |
| GitHub Actions CI (Python 3.12) | PENDING — not yet seen |
| docker-build (API image now has celery; worker image has sqlalchemy/asyncpg) | UNVERIFIED — CI |
| Soft/hard time limits and `SoftTimeLimitExceeded` under a prefork pool | UNVERIFIED — tests use the solo pool, which does not enforce limits |
| Downgrade guard of 0005 with QUEUED/INTERNAL_ERROR rows present | UNVERIFIED — only the empty-table path was run |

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

## Plan adjustments (confirmed by running the suite; approve in review)

1. `INTERNAL_ERROR` pulled from 5c into 0005 (5b must record unexpected exceptions).
2. `celery[redis]` added to the API dependency group (`uv.lock` regenerated).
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
