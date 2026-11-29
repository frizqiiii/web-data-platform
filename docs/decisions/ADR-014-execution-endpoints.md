# ADR-014: Execution Endpoints (Phase 5d)

## Status

Accepted (Phase 5). Decisions F1–F7 of the Phase 5d plan, approved before
implementation. **Deviates from Master Prompt §10** (endpoint contract), per
D7: the endpoint set below replaces the §10 shape for execution.

## Decision

| Endpoint | Role | Notes |
|---|---|---|
| `POST /api/v1/scrapers/{id}/execute` | OPERATOR+ | CSRF; optional `Idempotency-Key` |
| `GET /api/v1/jobs?organization_id=` | VIEWER+ | filters `scraper_id`, `status`; `limit` ≤ 200, `offset` |
| `GET /api/v1/jobs/{id}` | VIEWER+ | |
| `GET /api/v1/jobs/{id}/runs` | VIEWER+ | ordered by attempt, created_at, id |
| `GET /api/v1/runs/{id}` | VIEWER+ | |

1. **F1 – listing scope.** `GET /jobs` requires `organization_id` and goes
   through `require_membership`; non-members get 404 (ADR-004). The org
   filter is always applied, so a foreign `scraper_id` matches nothing.
   `GET /jobs/{id}` and `/runs/{id}` load the row, then check membership of
   *its* organization; missing and forbidden are both 404 (no IDOR oracle).
2. **F2 – status codes.** `202` new job; `200` idempotent replay (same
   body shape, `idempotent_replay: true`); `409` scraper not ACTIVE, no
   enabled targets, or key already used for another scraper; `422` invalid
   key (empty or > 128 chars).
3. **F3 – publish after commit.** Job, runs and the `JOB_TRIGGERED` audit
   row commit in one transaction; the broker send happens afterwards, in a
   thread (`asyncio.to_thread`) so it cannot stall the event loop. If
   publishing fails the response is still `202` with `undelivered_runs > 0`;
   runs stay QUEUED and the sweeper recovers them (ADR-013). **The sweeper is
   not scheduled until Phase 6**, so recovery is manual until then. A replay
   never republishes.
4. **F4 – exposed fields.** Runs expose `error {category, message,
   retryable}`, `not_before` and timestamps. They never expose
   `safe_response_headers`, tracebacks or dead-letter data (explicit
   allow-list in the response builder).
5. **F5 – no TTL** on idempotency keys (unique per organization, ADR-012).
6. **F6 – e2e.** `apps/worker/tests/tasks/test_api_execute_e2e.py` drives
   the real publisher, Redis, an in-process worker and PostgreSQL through
   the API. Only the engine adapter is scripted.
7. **F7 – DLQ read endpoint deferred** (candidate: ADMIN+, small later phase).

## Audit

`JOB_TRIGGERED` with metadata `{scraper_id, run_count, idempotent}`. The raw
`Idempotency-Key` is never stored (§44).

## Consequences

- No migration. `list_runs_for_job` ordering changed from `started_at`
  (NULL while QUEUED) to `attempt_number, created_at, id`.
- Not yet provided: cancellation (§30), job-trigger rate limit (Phase 13).
