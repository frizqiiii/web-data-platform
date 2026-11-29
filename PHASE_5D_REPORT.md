# Phase 5d Report: Execution Endpoints

Status: **IMPLEMENTED AND VALIDATED LOCALLY** (CI result: see below).

## Delivered

- `POST /scrapers/{id}/execute`, `GET /jobs`, `/jobs/{id}`, `/jobs/{id}/runs`,
  `/runs/{id}` (`apps/api/app/modules/executions/router.py`), ADR-014.
- `require_job`, `require_run`, `get_task_sender` (deps), `get_default_sender`.
- `list_jobs_for_organization`; `list_runs_for_job` ordering fix.
- Tests: `apps/api/tests/integration/test_execution_endpoints.py`,
  `apps/worker/tests/tasks/test_api_execute_e2e.py`.

## Validation (real local run, Python 3.14.7, test containers)

| Check | Result |
|---|---|
| ruff check / ruff format --check | PASS (161 files formatted) |
| mypy apps/ | PASS: no issues in 125 source files |
| `alembic check` (no migration in 5d) | PASS: no new upgrade operations |
| pytest | PASS: 339 passed (321 before 5d; +18) |
| CI | UNVERIFIED until the PR runs |

Fix during validation: the first run had 16 errors because the async
`world` fixture ran in a different event loop than the session-scoped test
loop (`asyncio_default_test_loop_scope = "session"`, shared module-level
engine/Redis client). Fixed with `@pytest_asyncio.fixture(loop_scope="session")`.

Known warning (pre-existing pattern, out of scope): `HTTP_422_UNPROCESSABLE_ENTITY`
deprecation in Starlette.

## Phase 5 closing summary (§67)

- Transient failures retry correctly: 5c unit + DB + real-broker e2e.
- Permanent failures reach the DLQ: 5c DB tests.
- Manual runs share the pipeline with future scheduled runs (§25): API ->
  `dispatch_job` -> queue -> worker, proven end to end by the 5d e2e.

### Open gaps

- Sweeper unscheduled until Phase 6 (manual invocation).
- Graceful shutdown UNVERIFIED (manual Docker check in `PHASE_5C_REPORT.md`).
- Prefork time limits / `SoftTimeLimitExceeded` UNVERIFIED (solo pool in tests).
- `countdown` ETA tasks hold prefetch slots (ADR-013 §4).
- No DLQ read endpoint, no cancellation, no trigger rate limit (Phase 13),
  no least-privilege worker DB role (Phase 13).
- Browser/Scrapy engines and a real CredentialProvider do not exist.
- Existing example.com integration test violates §79 (pre-existing).
