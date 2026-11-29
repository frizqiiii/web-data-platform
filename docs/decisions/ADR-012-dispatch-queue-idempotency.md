# ADR-012: Dispatch, Queue Routing and Idempotency (Phase 5b)

## Status

Accepted (Phase 5). Decisions D3, D6 and part of D4/D5 of the Phase 5
plan, approved before implementation.

## Context

Phases 4/5a gave a persisted execution history and a worker that can
build an `ExecutionContext` from a `scrape_runs` row. Nothing yet
created work, put it on a queue, or executed it from a message.

## Decision

1. **QUEUED state** on `jobs` and `scrape_runs`. Dispatch creates one
   QUEUED job and one QUEUED attempt-1 run per ENABLED target of an
   ACTIVE scraper, in one transaction (`dispatch_service.dispatch_job`).
   `scrape_runs.started_at` is NULL until a worker claims the run;
   `ck_scrape_runs_outcome_consistency` encodes the four states.
2. **Message = run id only** (§26). Task `worker.tasks.scrape.scrape_target`
   on queue `scrape.default`. All six §26 queues are declared; the
   scrape task is routed, ping stays on `maintenance`.
3. **API is a Celery client only.** `job_publisher.publish_runs` calls
   `send_task` by name AFTER commit. `celery[redis]` is added to the API
   dependency group (reverses the earlier "API image ships no Celery"
   assumption). Queue/task names are duplicated and drift-tested.
4. **Claim by compare-and-set.** The worker does
   `UPDATE ... SET status='RUNNING' WHERE id=:id AND status='QUEUED'`.
   A redelivered or duplicated message loses the CAS and is a no-op
   (`SKIPPED`). This is worker-level idempotency; `acks_late` +
   `task_reject_on_worker_lost` make redelivery possible, the CAS makes
   it safe.
5. **Outcome + finalize in one transaction.** `record_outcome` (CAS on
   RUNNING) then `try_finalize_job`, which locks the job row
   (`FOR UPDATE`) and finalizes only when no run is QUEUED/RUNNING. A
   job with one finished and one pending target stays RUNNING.
6. **Request idempotency (D6).** Optional `Idempotency-Key` ->
   `jobs.idempotency_key`, partial unique index on
   (organization_id, idempotency_key) WHERE NOT NULL. Same key + same
   scraper returns the existing job (nothing republished); same key +
   another scraper is `IdempotencyConflict` (409 at the endpoint, 5d).
   The race between concurrent requests is resolved by the unique index
   inside a SAVEPOINT.
7. **Failure recording.** Context-build failures: VALIDATION_ERROR
   (target/scraper no longer usable, version mismatch) or INTERNAL_ERROR
   (ownership inconsistency), never retryable. Unexpected exceptions and
   a missing adapter: `INTERNAL_ERROR`, never retryable, message holds
   only the exception TYPE. `INTERNAL_ERROR` was pulled forward from 5c
   into migration 0005 because 5b must be able to record it.
8. **`jobs.max_attempts`** is a snapshot of the retry budget (D4). In 5b
   it is stored (dispatch caller supplies it) but not yet used; 5c adds
   the global defaults and consumes it.

## Consequences / known gaps (tracked, not hidden)

- **Publish after commit can fail.** Runs stay QUEUED and nothing runs
  until re-published. A sweeper is deferred (5c/Phase 6).
- **Hard-killed worker** leaves a RUNNING row; a redelivered message is
  skipped by the CAS. Stale-RUNNING reclaim is 5c.
- **No retry yet.** A retryable failure is recorded FAILED and the job
  fails; retry/backoff/jitter/DLQ is 5c.
- `SoftTimeLimitExceeded` handling is best effort and UNVERIFIED under a
  prefork pool (tests use the solo pool, which does not enforce limits).
- Redis `visibility_timeout` (3600 s) must stay above the hard time
  limit (360 s) and, from 5c, the largest backoff; a unit test pins the
  first relation.
- Downgrade of 0005 raises if QUEUED / INTERNAL_ERROR / NULL-started_at
  rows exist rather than rewriting history.
- Audit `JOB_TRIGGERED`, endpoints and RBAC are 5d.

## Phase 5c update

The "no retry yet", "hard-killed worker" and "publish after commit can fail"
gaps above are addressed in ADR-013 (retry as a new QUEUED run, dead letters,
sweeper). The sweeper itself is not yet scheduled (Phase 6).
