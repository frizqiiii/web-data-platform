# PHASE 5a REPORT — Worker database access + ExecutionContext builder

## 1. Objective
Give the worker its own database access and the ability to build an
`ExecutionContext` from a persisted `scrape_runs` row (ADR-011).
Approved decisions: D1 (own Core layer, no `app.*` imports), D2
(`asyncio.run` per task, per-task `NullPool` engine), D9 (version
mismatch = refuse the run).

## 2. Implemented
- `apps/worker/worker/db/`: `tables.py` (Core tables), `engine.py`
  (`worker_engine`, NullPool), `context_builder.py`
  (`fetch_context_row`, pure `assemble_context`, `build_execution_context`,
  `RunNotFound`, `ContextInconsistent`, `TargetUnavailable`,
  `ScraperNotActive`, `ScraperVersionMismatch`).
- `WorkerSettings.database_url` (required); `sqlalchemy[asyncio]` +
  `asyncpg` added to the `worker` group; compose worker depends on postgres.
- ADR-011; notes in ADR-010 and the execution contract doc.

## 3. Files
Created: `apps/worker/worker/db/{__init__,tables,engine,context_builder}.py`,
`apps/worker/tests/db/{test_assemble_context,test_context_builder_db}.py`,
`apps/api/tests/unit/test_worker_db_drift.py`,
`docs/decisions/ADR-011-worker-database-access.md`, this report.
Modified: `apps/worker/worker/core/config.py`, `pyproject.toml`,
`docker-compose.yml`, `docs/decisions/ADR-010-...md`,
`docs/architecture/execution-command-contract.md`.

## 4. Database / API changes
None. No migration, no endpoint.

## 5. Tests added
- Unit (`test_assemble_context.py`): happy path, config copy, per-engine
  default timeout, 7 invalid timeouts, 5 tenant-chain mismatches,
  security-before-availability ordering, deleted/disabled target,
  3 inactive scraper states, version mismatch.
- Drift (`test_worker_db_drift.py`): 5 worker tables vs API models,
  `ACTIVE` literal, default timeouts vs config schemas.
- Integration, real Postgres (`test_context_builder_db.py`, 11):
  round trip, empty-config default, URL snapshot, unknown run,
  cross-tenant isolation, run claiming another tenant's org (denied),
  run pointing at another tenant's target (denied), deleted/disabled
  target, scraper disabled, version mismatch.

## 6. Verification (real results, run locally on Kali, Python 3.14.7)
| Check | Status | Evidence |
|---|---|---|
| `ruff check .` / `ruff format --check .` | PASS | "All checks passed!", 135 files formatted |
| `mypy apps/` | PASS | "no issues found in 105 source files" |
| Unit + drift tests (`test_assemble_context`, `test_worker_db_drift`) | PASS | 21 + 7 passed |
| Integration tests, real Postgres 16 (`test_context_builder_db`) | PASS | 11 passed |
| Full suite | PASS | 227 passed, 1 warning (pre-existing Starlette 422 deprecation) |
| Migrations 0001 -> 0004 on an empty database | PASS | upgrade ran clean |
| `alembic check` | PASS | "No new upgrade operations detected." |
| `uv.lock` regenerated | PASS | `M uv.lock` in the commit |
| GitHub Actions CI | PENDING | to be confirmed on the PR |
| Docker image build (worker with new deps) | UNVERIFIED | not run |
| Downgrade/upgrade cycle | NOT_APPLICABLE | no schema change (CI still runs it) |

Note: the first two integration runs failed for environmental reasons
only (test database containers not running / wrong `DATABASE_URL`
port), not code defects; the passing run above used containers on
55432/56379.

## 7. Security findings
- Tenant identity is taken only from persisted rows; the chain
  run/job/scraper/project/target is checked before anything else.
- Residual risk (ADR-004): the worker has broad DB credentials;
  least-privilege role deferred to Phase 13.

## 8. Known limitations / things to watch
- `DATABASE_URL` is now required by the worker; any worker test or
  process without it fails at settings load (CI and `.env` already have it).
- Re-checking `enabled`/`ACTIVE` at execution time is a conservative
  default of this phase (ADR-011), easy to relax.
- Nothing calls the builder yet (5b wires it into the task).
- `DEFAULT_TIMEOUT_SECONDS` duplicates the API schema defaults
  (drift-tested).

## 9. Traceability
§26 (IDs not payloads), §13 (tenant isolation), §28 groundwork: partially
addressed. Phase 5 overall: NOT COMPLETE (5b-5d pending).

## 10. Final status
Phase 5a: PASS locally (ruff, mypy, 227 tests, alembic check). Final PASS
once GitHub Actions CI is green. Docker image build remains UNVERIFIED.
