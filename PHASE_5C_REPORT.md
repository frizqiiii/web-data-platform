# Phase 5c Report — Retry, backoff/jitter, dead letters, reclaim, shutdown

Decisions E1–E8 approved before implementation (see ADR-013).

## Verification status (honest)

Authoring sandbox: ruff check/format and `compileall` PASS (executed). The
sandbox has no SQLAlchemy/Celery/Postgres/Redis, so EVERYTHING below is
UNVERIFIED until run locally/CI:

| Check | Status |
|---|---|
| mypy apps/ | UNVERIFIED |
| Migration 0006 up / down / up, `alembic check` | UNVERIFIED |
| Unit tests (retry policy, settings invariants, 0004→0006 replay vs models, drift) | UNVERIFIED |
| Integration tests (retry, DLQ, sweeper) on real Postgres | UNVERIFIED |
| E2E retry through real Celery worker + Redis | UNVERIFIED |
| Graceful shutdown (SIGTERM → warm shutdown) | UNVERIFIED — manual Docker procedure below |
| Docker image build with the new CMD | UNVERIFIED — CI docker-build |
| Prefork time limits / SoftTimeLimitExceeded | UNVERIFIED (solo pool in tests) |

## What changed

- **Migration 0006:** `scrape_runs.not_before`; `dead_letters` table
  (unique `run_id`, tenant-scoped, CHECKs). Downgrade refuses if DLQ has rows.
- **Model:** `DeadLetter`; `ScrapeRun.not_before`; API setting `job_default_max_attempts=3`.
- **Worker:**
  - `core/retry.py` (full-jitter backoff, `should_retry`) and settings with fail-fast timing invariants.
  - `db/writes.py`: `finish_run` (record, then retry-row or dead letter, then finalize, one transaction), `insert_retry_run`, `insert_dead_letter`.
  - `db/reclaim.py` and `tasks/maintenance.py` (`sweep`, task `reclaim_stale_runs`).
  - `tasks/scrape.py` reworked: retry scheduling after commit, safe traceback (frames only) for INTERNAL_ERROR.
- **Infra:** worker image runs `celery` directly (exec form); compose `stop_grace_period: 400s`.
- **Docs:** ADR-013; notes in ADR-012 and the execution contract.

## Defaults (E1)

max attempts 3 (API setting) · base backoff 30 s · cap 300 s · full jitter ·
stale RUNNING 900 s · stale QUEUED grace 300 s.

## Behaviour change to existing tests

Retryable failures now retry instead of failing the job immediately. Two 5b
tests used retryable categories; they now use non-retryable ones
(`PARSER_FAILURE`) and assert the dead-letter outcome. Intentional, not a regression.

## Tests added

- `apps/worker/tests/core/test_retry.py` — ceilings, cap, jitter range/spread, reproducibility, `should_retry`, unsafe settings rejected.
- `apps/worker/tests/tasks/test_retry_dlq_db.py` — transient→success (3 attempts), retry is a new row, exhaustion→DLQ, permanent→DLQ without retry, budget of 1, two-target job waits for the retrying target, publish failure leaves retry QUEUED, INTERNAL_ERROR traceback has no exception text, idempotent DLQ write, tenant scoping, sweeper (reclaim, leave recent alone, dead-letter when no attempts left, republish stale QUEUED but not pending retries, concurrent sweeps once, redelivered message skipped).
- `test_scrape_celery_e2e.py` — adds a transient-failure retry through the real broker.
- Drift: replay now covers 0006/`dead_letters`; reclaim task registered/routed; traceback cap; API default budget.

## Manual verification procedure — graceful shutdown (needs you)

```
docker compose build worker && docker compose up -d postgres redis worker
# dispatch a job whose adapter is slow, or use any running scrape, then:
docker compose stop worker      # should wait for the task, up to 400 s
docker compose logs worker | tail -50   # expect "Warm shutdown", task finished
```
Report what you see; until then this item stays UNVERIFIED.

## Known gaps (tracked)

- Sweeper not scheduled (Phase 6). Run manually: `celery -A worker.main call worker.tasks.maintenance.reclaim_stale_runs`.
- ETA/prefetch caveat of `countdown` retries (ADR-013 §4).
- No DLQ read endpoint; no endpoints/RBAC/`JOB_TRIGGERED` yet (5d).
- Cancellation deferred; job-trigger rate limit (Phase 13).

## Run locally

```
export DATABASE_URL=postgresql+asyncpg://platform:platform@localhost:55432/platform_test
export REDIS_URL=redis://localhost:56379/0
export ENVIRONMENT=test
uv lock && uv sync --all-groups
uv run ruff check . && uv run ruff format --check .
uv run mypy apps/
uv run alembic -c migrations/alembic.ini upgrade head
uv run alembic -c migrations/alembic.ini downgrade -1
uv run alembic -c migrations/alembic.ini upgrade head
uv run alembic -c migrations/alembic.ini check
uv run pytest -q 2>&1 | tail -30
```
