# ADR-011: Worker Database Access (Phase 5a)

## Status

Accepted (Phase 5). Decisions D1 and D2 of the Phase 5 plan, approved
before implementation.

## Context

ADR-010 deferred how the worker reaches PostgreSQL. Facts at the start
of Phase 5: `WorkerSettings` had only `redis_url`; the worker image
installs only the `worker` dependency group (no SQLAlchemy/asyncpg);
persistence code and models live in `apps/api`; ADR-008 forbids the
worker importing `app.*` and the API importing `worker.*`.

## Decision

### D1: the worker owns a thin SQLAlchemy Core layer (`worker/db`)

- `worker/db/tables.py`: Core `Table` definitions for only the
  columns the worker needs, for `projects`, `scrapers`, `targets`,
  `jobs`, `scrape_runs`.
- `worker/db/context_builder.py`: builds an `ExecutionContext` from a
  `scrape_runs` row (`run.id` -> `execution_id`).
- Nothing in `worker/` imports `app.*` or FastAPI.
- A unit test (`apps/api/tests/unit/test_worker_db_drift.py`) is the
  only place both sides are imported; it fails when a declared
  column's name, type class, length, nullability, timezone-awareness
  or foreign-key target stops matching the API model, or when the
  duplicated `ACTIVE` literal / default timeouts drift.

Rejected: importing the API's models (violates ADR-008); moving models
to `packages/` (large refactor of Phase 1-4 code and Alembic, no
Phase 5 benefit; may be revisited); an internal HTTP API for the worker
(puts the API in the worker's hot path, adds service credentials,
contradicts independent scaling, Section 54).

### D2: async bridge

Celery tasks are sync, engines async. Each task runs one
`asyncio.run(...)` and opens its own engine with `NullPool`
(`worker/db/engine.py`), disposed at the end. No connection outlives
its event loop or crosses a prefork boundary.

### Builder rules (queue message is never an authority)

The queue message will carry only a `run_id` (Section 26). Everything
else is loaded from the row. One joined SELECT gives a single
consistent snapshot; checks run in this order, each a distinct
non-retryable exception:

1. tenant-chain consistency (run/job/scraper/project/target agree on
   organization, project, scraper, engine) -> `ContextInconsistent`
2. target still exists and is enabled -> `TargetUnavailable`
3. scraper still `ACTIVE` -> `ScraperNotActive`
4. `scraper.version == job.scraper_version` -> `ScraperVersionMismatch`
   (ADR-005 keeps no configuration history, so a changed version means
   the job's snapshot can no longer be reproduced; the run must fail,
   not execute a different configuration)

`url` is the run's `target_url` snapshot, not the target's current URL.
The HTTP engine still re-validates it for SSRF at fetch time.
`timeout_seconds` comes from the configuration, falling back to the
engine's default when the key is absent.

Checks 2 and 3 (re-checking `enabled` / `ACTIVE` at execution time)
are conservative defaults chosen in Phase 5a, not separately
approved decisions: stopping a scraper or target should stop further
fetches, including already-queued ones. They are small and can be
relaxed.

## Consequences

- `WorkerSettings.database_url` is required (fail fast, Section 58).
  The worker needs `DATABASE_URL` wherever it runs; compose's worker
  now depends on postgres.
- `sqlalchemy[asyncio]` and `asyncpg` join the `worker` dependency
  group; `uv.lock` must be regenerated (`uv lock`).
- Schema changes touching these five tables must update `worker/db`
  too; the drift test enforces that.
- Accepted risk (ADR-004): the worker is a trusted component with
  database credentials. Isolation holds only because the builder takes
  tenant identity from persisted rows and checks the chain. A
  least-privilege database role for the worker is a Phase 13 item.
- Phase 5a is read-only. Recording results from the worker is 5b.

## Out of scope for 5a

Dispatch, the Celery scraping task, `QUEUED` status, migration 0005,
retries/DLQ, endpoints.

## Phase 5b update: the worker now writes

`worker/db/writes.py` adds compare-and-set writes (claim, record
outcome, finalize job); the Core tables gained the columns those
writes need. Still no inserts/deletes and no access to scrapers,
targets or projects beyond reads. See ADR-012.
