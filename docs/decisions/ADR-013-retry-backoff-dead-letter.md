# ADR-013: Retry, Backoff, Dead Letters, Reclaim and Graceful Shutdown (Phase 5c)

## Status

Accepted (Phase 5). Decisions E1–E8 of the Phase 5c plan, approved before
implementation. Completes the retry/DLQ part of §67 and §27/§29.

## Decision

1. **Retry = a new run row.** When a run fails with `retryable = true` and
   `attempt_number < jobs.max_attempts`, `finish_run` inserts a NEW QUEUED
   `scrape_runs` row (attempt + 1, same job/target) in the SAME transaction
   that records the failed outcome. The failed attempt is never overwritten.
   `max_attempts` counts the first try (3 = at most 3 attempts in total).
   A run whose target was deleted (`target_id IS NULL`) is not retried.
2. **Full-jitter backoff (E1).** Delay before the next attempt is
   `uniform(0, min(cap, base * 2^(attempt-1)))` with base 30 s and cap 300 s.
   Values live in `WorkerSettings`; startup fails fast if the cap is not
   below the Redis `visibility_timeout` (3600 s) or if
   `stale_running_seconds` (900) is not above the task hard time limit (360).
3. **Where the default budget lives (E2).** `job_default_max_attempts = 3`
   is an API setting (the API creates the job and must not import `worker.*`);
   it is snapshotted into `jobs.max_attempts`. Backoff/cap/stale thresholds
   are worker settings. This refines D4.
4. **Delay mechanism (E3).** The worker sends the retry message AFTER commit
   with a Celery `countdown`. Known caveat: ETA tasks count toward a worker's
   prefetch slots, so many simultaneous retries can hold slots for up to the
   cap. Acceptable at current volume; the planned move is DB-driven delay
   (`not_before` + sweeper) once Phase 6 provides a periodic runner.
   `scrape_runs.not_before` is already written on retry rows for that reason.
5. **Dead letters (E6/D5).** Every terminal failure (non-retryable, or budget
   exhausted) inserts one `dead_letters` row, idempotent on `run_id`, tenant
   scoped (`organization_id`). `run_id` is the payload reference (the message
   is just the run id). `traceback` is filled only for INTERNAL_ERROR, is
   frames only (no exception text), capped at 4000 characters, and must not
   be exposed to normal roles. No read endpoint yet (E8).
6. **Job finalization.** A job finalizes only when no run is QUEUED/RUNNING;
   a pending retry therefore keeps it open, and the job status is derived
   from the LATEST attempt per target.
7. **Sweeper (E4/E5).** `worker.tasks.maintenance.sweep`:
   - RUNNING runs claimed more than `stale_running_seconds` ago are failed
     as `READ_TIMEOUT`, retryable, via the normal `finish_run` path (so they
     retry or dead-letter like any failure);
   - QUEUED runs whose `coalesce(not_before, created_at)` is more than
     `stale_queued_grace_seconds` (300 s) in the past are republished without
     any state change (a duplicate message is harmless: the claim is a CAS).
   It is NOT scheduled yet: the periodic trigger arrives with the Phase 6
   scheduler. Until then it runs only when invoked
   (`celery -A worker.main call worker.tasks.maintenance.reclaim_stale_runs`).
8. **Graceful shutdown (E7).** The worker image now runs `celery` directly
   in exec form (not `uv run celery`) so Celery is PID 1 and receives
   SIGTERM (warm shutdown: finish the running task, take no new ones).
   Compose sets `stop_grace_period: 400s`, above the 360 s hard limit.

9. **Inconsistent ownership.** If a run's organization does not match its
   job's, the failure is recorded (FAILED) but nothing else happens: no
   retry, no dead letter, no job finalization, because the tenant cannot be
   trusted (ADR-004). It is logged at error level. The sweeper isolates each
   run so one bad row cannot stop a sweep.

## Consequences / known gaps

- Sweeper is unscheduled until Phase 6; a hard-killed worker's RUNNING run
  stays RUNNING until the sweeper is invoked.
- Graceful shutdown is verified only by a manual Docker procedure (send a
  task, `docker compose stop worker`, observe it finish). Not automatable in
  CI here; reported as such.
- A sweeper that fails a run which is in fact still alive makes the live
  worker's later `record_outcome` a no-op (CAS); the run is retried, so a
  slow-but-alive task may execute twice. Bounded by the 900 s threshold being
  well above the 360 s hard limit.
- Soft-time-limit handling is still UNVERIFIED under a prefork pool.
- Downgrade of 0006 refuses while `dead_letters` has rows.
- Endpoints, RBAC, `JOB_TRIGGERED` audit and the `job_default_max_attempts`
  wiring into dispatch are 5d.
