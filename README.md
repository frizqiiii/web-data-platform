# Web Data Acquisition & Automation Platform

[![CI](https://github.com/frizqiiii/web-data-platform/actions/workflows/ci.yml/badge.svg)](https://github.com/frizqiiii/web-data-platform/actions/workflows/ci.yml)
[![Security & Build](https://github.com/frizqiiii/web-data-platform/actions/workflows/security.yml/badge.svg)](https://github.com/frizqiiii/web-data-platform/actions/workflows/security.yml)

Web scraping, job execution and (planned) scheduling platform, built as a
**Modular Monolith API + Distributed Celery Workers** following a phased
Master Engineering Prompt. Every status below is backed by a command that
was actually run; anything else is marked `UNVERIFIED` or `NOT IMPLEMENTED`.

## Status (honest)

| Phase | Scope | Status |
|---|---|---|
| 0 | Foundation: config, Docker Compose, logging, CI | PASS (CI green) |
| 1 | Identity, organizations, RBAC, opaque Redis sessions, tenant isolation | PASS (CI green); backlog: refresh-token reuse not integration-tested against real Redis, no audit-log content test |
| 2 | Projects, scrapers, targets, SSRF validation at creation time | PASS (CI green) |
| 3 | Engine abstraction, HTTP engine, SSRF re-validation + DNS-rebinding IP pinning | PASS (CI green, 138 tests at merge, Docker images build) |
| 4 / 4.5 | Execution history (`jobs`, `scrape_runs`), persistence service | Implemented; verified locally, see `PHASE_4_REPORT.md` |
| 5a-5d | Queue dispatch + idempotency, worker DB access, retry/backoff/DLQ, execution endpoints | Implemented; 339 tests pass locally. **CI for 5d: UNVERIFIED until its PR run is green** |
| 6 | Scheduler: cron, timezone/DST, SKIP LOCKED claim, multi-instance safe dispatch, loop process | **PASS** against the acceptance criterion: 468 tests pass locally, scheduler container verified in Docker, see `PHASE_6_REPORT.md`. UNVERIFIED: multi-container run, a real sweeper trigger, CI on `main` after stage 5 |
| 7 | Data pipeline (ADR-016): schema, parse, validate, normalize, dedupe, versioned storage | **PASS** against the acceptance criterion: 744 tests pass locally on real PostgreSQL, including 29 data integrity tests; CI of stages 2-5 UNVERIFIED; a Docker real-worker extraction was observed once (1 record created) during the Phase 8 Docker run on 2026-12-09, see `PHASE_7_REPORT.md`, `PHASE_8_REPORT.md` |
| 8 | Object storage and raw document retention (ADR-017, ADR-018): capture, verified download/delete API, retention sweeps, reconciliation, replay | **PARTIAL**: all 6 stages implemented and merged; 970 tests pass locally on real PostgreSQL (6 skipped without a storage endpoint), 68 storage and end-to-end tests pass against SeaweedFS, and one scripted Docker run with the real api and worker passed. Not PASS because: GitHub Actions results UNVERIFIED, encryption self-test NOT IMPLEMENTED, observability partial. UNVERIFIED: real AWS S3. See `PHASE_8_REPORT.md` |
| 9-18 | Dashboard, analytics, notifications, observability, hardening, k8s/Helm/Terraform, ... | **NOT IMPLEMENTED** |

The project is **not production ready** (`PRODUCTION READINESS: NOT READY`
until the remaining phases and a final audit are done).

## 1. Architecture

```mermaid
flowchart LR
    Client[Client] --> API[FastAPI<br/>modular monolith]
    API --> PG[(PostgreSQL)]
    API --> Redis[(Redis)]
    API -- dispatch_job --> Q[[Celery queue<br/>Redis broker]]
    Q --> W[Workers 1..N]
    W --> Engine[Engine resolver]
    Engine --> HTTP[HTTP engine<br/>SSRF + IP pinning]
    Engine -.-> Stubs[Browser / Scrapy<br/>ENGINE_UNSUPPORTED]
    W --> PG
    W -- retries exhausted --> DLQ[(Dead-letter records)]
    Sched[Scheduler process<br/>cron, claim, dispatch] -.-> Q
```

Flow that is implemented and proven end to end by tests:
`POST /api/v1/scrapers/{id}/execute` -> `dispatch_job` (idempotent) -> Celery
queue -> worker -> HTTP engine -> `scrape_runs` row (retries with backoff and
DLQ on permanent failure). Decisions are recorded in `docs/decisions/`
(ADR-001 to ADR-014); see also `docs/architecture/overview.md`.

## 2. Security highlights

- **SSRF, two layers.** Targets are validated when created (Phase 2) and
  re-validated at execution time. The worker resolves the hostname once,
  rejects private, loopback, link-local (incl. cloud metadata), multicast and
  reserved addresses, then connects to the **pinned IP** with the original
  `Host` header and TLS SNI, so DNS rebinding cannot swap the address between
  check and use. Redirects are followed manually, each hop re-validated and
  re-pinned; HTTPS->HTTP downgrade is blocked. See ADR-006, ADR-009 and
  `apps/worker/tests/engines/http/test_http_engine_pinning.py`.
- **Tenant isolation** enforced in the service layer (ADR-004) with explicit
  cross-tenant tests.
- **Sessions** are opaque Redis-backed tokens with rotation (ADR-003).
- **CI security checks:** `pip-audit` on the locked dependencies, gitleaks
  secret scan, Docker image build (`.github/workflows/security.yml`).

## 3. Technology Stack

| Layer | Choice |
|---|---|
| API | FastAPI, SQLAlchemy (async), Alembic, Pydantic |
| Worker | Celery |
| Queue/Broker | Redis |
| Database | PostgreSQL 16 |
| Object storage | S3-compatible (`packages/storage`, boto3): AWS S3 in production, SeaweedFS for local/CI (ADR-017) |
| Frontend (Phase 9, planned) | Next.js, TypeScript |
| HTTP client | httpx |
| Logging | structlog |
| Dependency management | uv (Python), pnpm (Node) |
| Lint/format | ruff |
| Type checking | mypy |
| Testing | pytest, pytest-asyncio |
| CI | GitHub Actions |

## 4. Repository Structure

```
apps/api/         FastAPI application (modular monolith)
apps/worker/      Celery worker, engines, tasks (retry, DLQ, sweeper)
apps/scheduler/   Scheduler process: loop, claim/dispatch, heartbeat (ADR-015)
frontend/         Dashboard (not scaffolded until Phase 9)
packages/         Shared code (security/url_safety: SSRF validation used by API and worker)
migrations/       Alembic migrations
infrastructure/   Docker, Kubernetes, Helm, Terraform (k8s/helm/terraform empty until Phase 16)
docs/             Architecture, ADRs, operations, security, API docs
tests/            Cross-cutting integration/e2e/performance tests
```

## 4. Local Setup

Prerequisites: Python 3.12+, [uv](https://docs.astral.sh/uv/), Docker
and Docker Compose, Node.js + pnpm (only needed once Phase 9 starts).

```bash
git clone https://github.com/frizqiiii/web-data-platform.git
cd web-data-platform
cp .env.example .env
uv sync --group api --group worker --group scheduler --group dev
```

## 5. Environment Variables

See `.env.example` for the full list with comments. Required at
minimum: `DATABASE_URL`, `REDIS_URL`. Never commit a real `.env`.

## 6. Database & Migrations

```bash
docker compose up -d postgres
uv run alembic -c migrations/alembic.ini upgrade head     # apply
uv run alembic -c migrations/alembic.ini downgrade -1     # roll back one step
uv run alembic -c migrations/alembic.ini revision -m "description"   # new migration
```

## 7. Running the API

```bash
docker compose up -d postgres redis
uv run uvicorn app.main:app --reload --app-dir apps/api
curl localhost:8000/health
curl localhost:8000/ready
```

## 8. Running the Worker

```bash
docker compose up -d redis
uv run celery -A worker.main worker --loglevel=INFO --app-dir apps/worker
```

## 9. Running the Scheduler

```bash
uv run python -m scheduler.main        # runs until SIGTERM/SIGINT
```

Each tick claims due schedules (`FOR UPDATE SKIP LOCKED`), creates one job
per fire through the same rows as a manual run, publishes the runs after
commit and, every `SWEEPER_INTERVAL_SECONDS`, triggers the retry/DLQ
sweeper. Several instances may run at once. Settings (all optional except the
two URLs): `POLL_INTERVAL_SECONDS` (5), `BATCH_SIZE` (50),
`SWEEPER_INTERVAL_SECONDS` (60), `JOB_DEFAULT_MAX_ATTEMPTS` (3),
`HEARTBEAT_PATH`, `HEARTBEAT_MAX_AGE_SECONDS`. Health is a heartbeat file
checked by `python -m scheduler.healthcheck` (Docker HEALTHCHECK).

### Schedule API

| Method | Path | Minimum role |
|---|---|---|
| `POST` | `/api/v1/scrapers/{id}/schedules` | MANAGER |
| `GET` | `/api/v1/scrapers/{id}/schedules` | VIEWER |
| `GET` | `/api/v1/schedules?organization_id=...` (filters `scraper_id`, `enabled`) | VIEWER |
| `GET` | `/api/v1/schedules/{id}` | VIEWER |
| `PATCH` | `/api/v1/schedules/{id}` (cron, timezone, misfire policy/grace) | MANAGER |
| `POST` | `/api/v1/schedules/{id}/pause` and `/resume` | OPERATOR |
| `DELETE` | `/api/v1/schedules/{id}` (job history is kept) | MANAGER |

Cron is the standard 5-field form; `timezone` is an IANA name (default `UTC`).
`next_run_at` is computed by the server. A schedule of another organization
is indistinguishable from one that does not exist (404). Every mutation is
written to `audit_logs`.

## 10. Running the Frontend

Not scaffolded yet (Phase 9). See `frontend/dashboard/README.md`.

## 11. Running Tests

```bash
# Unit tests only:
uv run pytest -m "not integration"

# Full suite, including integration tests (requires docker-compose up):
docker compose up -d postgres redis
uv run pytest --cov --cov-report=term-missing
```

## 12. Docker

```bash
docker compose up -d --build
docker compose ps        # all services should report healthy
```

`scheduler` now starts with the rest of the stack and reports healthy while
its heartbeat is fresh. If host port 5432 is
taken, override the postgres port mapping in a local, untracked
`docker-compose.override.yml`.

## 13. API Documentation

Once the API is running: `http://localhost:8000/docs` (Swagger UI).
Implemented under `/api/v1`: `/auth` (register, login, refresh, logout, me),
`/organizations`, `/projects`, `/projects/{id}/scrapers`, `/scrapers`,
`/scrapers/{id}/targets`, `/targets`, `POST /scrapers/{id}/execute`, `/jobs`,
`/jobs/{id}`, `/jobs/{id}/runs`, `/runs/{id}`, `/scrapers/{id}/schedules`, `/schedules`, plus
`/health` and `/ready`. Not implemented: job cancellation, datasets, records,
exports, analytics.

## 14. Security Considerations

See "Security highlights" above and `docs/security/`. Known gaps: no
least-privilege worker DB role, no rate limiting on job triggering, no
CSRF/security-header review yet (all Phase 13).
Secrets are never committed (`.env` is gitignored; only `.env.example`).

## 15. Deployment Overview

Not implemented. Kubernetes/Helm/Terraform directories exist as
empty placeholders reserved for Phase 16 — populating them now with
no application to deploy would be premature.

## 16. Known Limitations (through Phase 8)

- Scheduled jobs write no audit_logs row (system actor); schedule changes are
  audited, the resulting jobs are not.
- The scheduler is the only thing that triggers the retry/DLQ sweeper, and
  it has no restart policy yet; scheduler observability is logs plus a
  heartbeat health check (no metrics). See `docs/operations/README.md`.
- Frontend, exports, analytics, notifications: not built.
- Raw documents are retained only for scrapers that opt in
  (`configuration.storage`); extraction supports HTML and JSON only. Record
  version retention is a per-dataset setting applied by a sweep; there is no
  dataset purge API. See `PHASE_7_REPORT.md`, `PHASE_8_REPORT.md`.
- Browser and Scrapy engines are interface-only (`ENGINE_UNSUPPORTED`, ADR-008).
- No real `CredentialProvider`: `Scraper.credential_reference` is only an
  identifier, so authenticated scrapers cannot run.
- Graceful worker shutdown: PASS in one manual Docker check (2026-12-01); prefork task time limits:
  UNVERIFIED (`PHASE_5C_REPORT.md`).
- No DLQ read endpoint, no run cancellation, no trigger rate limit.
- The example.com integration test depends on a live site (violates master
  prompt section 79; to be replaced by a local fixture server).
- API responses do not use the `{"data","meta"}` envelope (ADR-007).
- Object storage (ADR-017, ADR-018): the compose `storage` service is SeaweedFS (digest-pinned, dev credentials); the MinIO upstream images were withdrawn and MinIO was rejected. SeaweedFS cannot do server-side encryption, so local/CI use `STORAGE_ENCRYPTION=none`; production needs `sse-s3` or `sse-kms` (enforced at startup, not actively verified against the provider). Behaviour on real AWS S3 is UNVERIFIED. Replay of a retained document is a worker task with no API trigger.
- Per-phase detail and open gaps: `PHASE_*_REPORT.md`.
