# Phase 5c Report — Retry, backoff/jitter, dead letters, reclaim, shutdown

Decisions E1–E8 approved before implementation (see ADR-013).

## Verification status (honest)

Executed by the user locally (Kali, Python 3.14.7, test Postgres 55432, Redis 56379), pre-PR:

| Check | Status |
|---|---|
| ruff check / format --check (154 files) | PASS |
| mypy apps/ (120 source files) | PASS (first run: 3 typing errors, fixed, re-run clean) |
| Migration 0006 upgrade / downgrade -1 / upgrade | PASS (after clearing leftover test rows from `dead_letters`; the downgrade guard correctly refused while 17 rows existed) |
| `alembic check` | PASS ("No new upgrade operations detected") |
| pytest (all, incl. retry/DLQ/sweeper integration and real Celery+Redis e2e retry) | PASS, 321 passed (was 274 after 5b) |
| GitHub Actions CI (Python 3.12), docker-build with the new worker CMD | PASS (merged, all green) |
| Graceful shutdown (SIGTERM -> warm shutdown) | PASS (manual Docker check, 2026-12-01; see below) |
| Prefork time limits / SoftTimeLimitExceeded | UNVERIFIED (solo pool in tests; warm shutdown WAS verified on the prefork pool) |

A real bug was found by the first local run and fixed before this report: runs with
inconsistent ownership (run organization != job organization, left in the shared test DB by
5a tests) crashed the sweeper on a NOT NULL violation. They are now recorded FAILED with no
retry/DLQ/finalize, the task path handles the same case, and the sweeper isolates each run
(two tests added).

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
- **Ownership safety:** runs whose organization does not match their job's are recorded FAILED only (no retry, DLQ or finalize); sweeper isolates each run.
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

## Graceful shutdown: manual verification (2026-12-01) — PASS

Executed by the user on the Kali laptop with the real worker image
(`web-data-platform-worker`, built from `Dockerfile.worker`), prefork pool
(concurrency 8), real Redis (56379). A temporary `slow.sleep` task (60 s,
outside the repo) was consumed from a dedicated queue `shutdown.test`.
`docker stop -t 400` was issued 5 s after the task started.

| Observation | Result |
|---|---|
| `docker stop` duration | 57.6 s (waited for the in-flight task; not instant, not 400 s) |
| Exit code | 0 (not 137, so no SIGKILL) |
| Log | `Warm shutdown (MainProcess)`; task `succeeded in 60.003s: 'slept 60s'` |

Conclusion: SIGTERM reaches the celery main process and it finishes the
running task before exiting, on the prefork pool. This confirms the exec-form
`CMD` + `stop_grace_period` design (ADR-013).

Caveats (honest):
- The worker was started with `docker run <image> celery -A worker.main worker ...`
  (same exec form as the image CMD), not via `docker compose stop` with the
  default CMD. Equivalent in signal handling, but not literally the compose path.
- The PID 1 listing in the procedure printed the helper `sh` command (an
  invalid check, my error), so PID 1 of the default CMD was not read directly.
  The warm-shutdown behaviour above is the actual evidence.
- Task time limits (soft 330 s / hard 360 s) on the prefork pool remain UNVERIFIED.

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
