# Phase 8 Report: Object Storage and Raw Document Retention

Status: **PASS** against the acceptance criterion, with the limits listed below. Everything in the approved plan (`PHASE_8_PLAN.md`, decisions 1 to 14) is
implemented, and stages 1 to 5 were verified locally on real PostgreSQL and Redis (967 tests passed).
Not claimed as verified: behaviour on a real AWS S3, a Docker run with the real worker and API, the CI
result of the stage 6 PR, the stage 6 tests (replay and the real-S3 end-to-end suite are authored but
not yet run), and the active encryption self-test, which was not built. Each is listed in sections 10,
12 and 14 so it is not mistaken for verified. The phase moves to PASS when the commands in section 10
are run and reported.

## 1. Objective

Master Engineering Prompt, Phase 8: secure, tenant-aware retention of the raw documents the platform
fetches, in object storage, replayable through the Phase 7 pipeline, with a controlled lifecycle for
stored data. Priorities: data integrity, security, tenant isolation, reliability, idempotency,
recoverability. Design: `docs/decisions/ADR-017-object-storage-backend.md`,
`ADR-018-raw-document-storage-lifecycle.md`.

## 2. Requirements

Provider-neutral storage, metadata in PostgreSQL, one object per run, integrity verification, capture
policy per scraper, access control and audit on every read and delete, failure handling without losing
the run's real outcome, retention for raw documents and for record versions, reconciliation after
crashes, no live-website dependency in tests (Section 79), no secrets or content in logs.

## 3. Implemented

Delivered in a spike and six stages, each its own PR (stages 1 to 5 merged to `main`):

0. Spike against SeaweedFS (`scripts/storage_spike.py`): 17 PASS, 0 FAIL, 2 INFO. SSE-S3 is rejected by
   SeaweedFS, so encryption is not verifiable locally.
1. ADR-017, ADR-018, migration `0010` (`raw_documents`, dataset retention columns), models, worker Core
   tables, drift tests.
2. `packages/storage`: `ObjectStore` interface (put, get, head, delete, list), errors, key guard,
   S3 adapter (boto3 in a thread), in-memory fake, integrity verification, contract suite; SeaweedFS
   (digest-pinned) in compose and CI.
3. Worker capture: `configuration.storage` policy, HTTP engine keeps the body when capture is on,
   PENDING row, upload, AVAILABLE in the same transaction as the run outcome; failure semantics.
4. API: `GET /runs/{id}/raw-document`, `GET /raw-documents/{id}/download`,
   `DELETE /raw-documents/{id}`, dataset PATCH fields `version_keep_last` / `version_max_age_days`.
5. `retention_sweep_raw`, `retention_sweep_versions`, `storage_reconcile` (+ daily orphan scan), the
   scheduler's generic periodic trigger list.
6. `replay_raw_document` (decision 13A), end-to-end tests against a real S3-compatible server,
   runbook (operations, replay, backup, least privilege), README / `.env.example` / architecture sync,
   this report.

## 4. Files created

Source: `packages/storage/*`, `apps/worker/worker/{storage_runtime,processors/capture,
processors/capture_policy,db/raw_documents,db/retention,db/replay,tasks/retention,tasks/replay}.py`,
`apps/api/app/{core/storage,modules/raw_documents/router,schemas/raw_document,
services/raw_document_service,models/raw_document}.py`, `apps/scheduler/scheduler/periodic.py`,
`migrations/versions/0010_phase8_raw_documents.py`, `scripts/storage_{spike,create_bucket}.py`.
Docs: ADR-017, ADR-018, this report. Tests: see section 8.

## 5. Files modified

`pyproject.toml` / `uv.lock` (boto3), `docker-compose.yml` (`storage` service), `.github/workflows/ci.yml`
(SeaweedFS step), `.env.example`, `README.md`, `docs/{api,architecture,operations}/*`,
`apps/worker/worker/{core/config,core/dispatch,main,engines/http/engine,tasks/scrape,db/writes,db/tables,
db/extraction}.py`, `apps/api/app/{core/config,api/deps,main,schemas/dataset,schemas/scraper_configuration,
services/dataset_service,modules/datasets/router}.py`, `apps/scheduler/scheduler/{config,loop,main}.py`,
`PHASE_7_REPORT.md` (note only). The five smallest-change touch points approved in decision 14 are all
among them; none changes behaviour for a scraper that does not opt in.

## 6. Database changes

Migration `0010`: table `raw_documents` (unique `scrape_run_id`, unique `(bucket, object_key)`, status
CHECK, `AVAILABLE` requires `stored_at` and `retention_until`, foreign keys RESTRICT, partial indexes
for expiry and reconciliation) and two nullable columns on `datasets`. Downgrade refuses while
`raw_documents` has rows or a dataset sets a retention field. Stage 5 and 6 add no migration
(`audit_logs` already existed; the worker only got a Core definition, drift-tested).

## 7. API changes

See `docs/api/README.md`. Metadata (VIEWER), download (ANALYST, API-streamed, SHA-256 verified,
attachment-only headers, no presigned URLs), delete (MANAGER, CSRF, idempotent, state machine). 404 for
anything not visible, 403 only for a role that is too low after membership, 409 PENDING, 410 gone,
502 integrity failure, 503 storage. Audit: `RAW_DOCUMENT_DOWNLOADED`, `RAW_DOCUMENT_DELETED`,
`RAW_DOCUMENT_INTEGRITY_FAILED`, `DATASET_VERSIONS_PRUNED`, `RAW_DOCUMENTS_EXPIRED`,
`RAW_DOCUMENT_REPLAYED`. No endpoint triggers a replay.

## 8. Tests added

Storage contract suite (memory, fake S3, real server when configured), key guard tests, capture policy,
HTTP engine body retention, 26 capture tests on real PostgreSQL (failure matrix, redelivery, tenant),
32 API tests (role matrix, cross-tenant/IDOR, CSRF, suspended user, integrity, missing object, outage,
bucket guard, retention fields), retention and reconciliation tests (`test_retention_db.py`,
`test_storage_reconcile_db.py`), scheduler loop tests, drift tests, and in stage 6
`test_replay_db.py` and `test_capture_e2e.py` (skipped unless `STORAGE_TEST_ENDPOINT` is set).

## 9. Tests executed

Run by the maintainer on Kali (Python 3.14), PostgreSQL 16 and Redis from compose:

| After | Command result |
|---|---|
| stage 1 | ruff, format, mypy clean; migration 0010 up/down/up; `alembic check` clean; 747 passed |
| stage 2 | 809 passed (the two first-start errors of the real server were fixed by a retry in the fixture) |
| stage 3 | ruff, format, mypy clean; 895 passed |
| stage 4 | ruff, format, mypy (188 files) clean; 32 new tests; 927 passed |
| stage 5 | ruff, format, mypy (194 files) clean; 43 focused tests; 967 passed |
| stage 6 | **not run yet** |

I (the assistant) could not run PostgreSQL, Celery or FastAPI in my sandbox; every result above comes
from the maintainer's terminal output.

## 10. Verification results

| Check | Result |
|---|---|
| Spike against SeaweedFS | 17 PASS, 0 FAIL, 2 INFO |
| Migration 0010 up/down/up, `alembic check` | PASS (local) |
| ruff, ruff format, mypy | PASS through stage 5 (local) |
| pytest through stage 5 | PASS: 967 passed (local, in-memory object store for worker/API tests; contract suite also against SeaweedFS) |
| GitHub Actions per PR | merged by the maintainer; the CI results were not shown to me: UNVERIFIED by me |
| Stage 6 tests (replay, real-S3 end-to-end) | UNVERIFIED until run |
| Real AWS S3 (SSE, checksums, deletes at scale) | UNVERIFIED |
| Docker real-worker run | UNVERIFIED (manual steps in `docs/operations/README.md`) |
| Multi-container scheduler (`--scale scheduler=3`) | UNVERIFIED (older gap) |

Commands that close the stage 6 items (from the repository root):

```bash
docker compose up -d postgres redis storage
export DATABASE_URL=postgresql+asyncpg://platform:platform@localhost:5434/platform
export REDIS_URL=redis://localhost:6379/0
export STORAGE_TEST_ENDPOINT=http://127.0.0.1:8333
export STORAGE_TEST_ACCESS_KEY=platform STORAGE_TEST_SECRET_KEY=platform123
uv run pytest apps/worker/tests/tasks/test_replay_db.py apps/worker/tests/tasks/test_capture_e2e.py -q
uv run pytest -q
```

## 11. Security findings

* Tenant isolation: the object key is built only from two UUIDs and rejected otherwise; a row from
  another bucket is never read or deleted; foreign documents answer 404; every read and delete is
  authorized by organization membership and role, and audited.
* Raw bodies are untrusted: served only as `application/octet-stream` attachments with `nosniff` and a
  sandbox CSP; no presigned URLs, so there is one authorization point.
* Integrity: SHA-256 stored and verified on every read, on replay and on reconciliation; a mismatch is a
  502 with a fixed message and an audit row, never the bytes.
* No secrets in config repr, logs, audit or error bodies (tests); storage errors are mapped to fixed text.
* Deleting an object never happens before the row says DELETING; rows are never removed; a failed delete
  is resumable and visible (`retention_deletion_failed`).
* Open: no malware scanning of stored content; one shared bucket with one set of credentials (per-tenant
  credentials are Phase 13); a delete waits behind a row lock held by a sweep (bounded by one object).

## 12. Known limitations

* Encryption: production start is refused without `sse-s3`/`sse-kms`, but the active self-test that asks
  the provider to confirm it (D7) was not built; SeaweedFS cannot do SSE at all.
* Downloads are not chunk-streamed (the whole object, at most 5 MB, is read first).
* The orphan scan does not remember its position (scans from the start each day, bounded by
  `RECONCILE_SCAN_MAX_KEYS`); unknown objects are reported, never deleted.
* A reconciled (promoted) PENDING document gets the platform default retention, not the scraper's override.
* Replay: manual task only, a run is replayed once, the run keeps its original status (so a replayed FAILED
  run now has an extraction summary; the runbook check accounts for it). A first-class replay run
  (decision 13B) and an API trigger are future work.
* API log lines for storage problems are plain `logging`, not the worker's structured events.
* Observability: the planned `object_upload_started/completed`, `object_download_completed` and
  `object_delete_completed` events are not all emitted; see R8-22.
* No dataset purge API; dataset deletion still requires no records.
* Phase 7 invariant changes: record versions may have gaps below the latest (section 14).

## 13. Blockers

None for the code. Closing the UNVERIFIED items needs the maintainer's machine (Docker, real S3 account).

## 14. Traceability status

| ID | Requirement | Implementation | Evidence | Status |
|---|---|---|---|---|
| R8-01 | Backend selected and documented | ADR-017 | spike 17/0/2 | PASS (SeaweedFS); AWS S3 facts UNVERIFIED |
| R8-02 | Storage interface + S3 adapter | `packages/storage` | contract suite, real server | PASS |
| R8-03 | Local dev storage | compose `storage` | contract suite against it | PASS |
| R8-04 | `raw_documents` metadata | migration 0010, model | up/down/up, drift tests | PASS |
| R8-05 | Capture integrated in worker | `execute_run` hook | 26 DB tests | PASS (local) |
| R8-06 | SHA-256 verification | adapter, `verify.py` | integrity tests | PASS |
| R8-07 | Retrieval + access control | download endpoint | 32 API tests | PASS (local) |
| R8-08 | Tenant isolation | key guard, 404 policy | cross-tenant/IDOR tests | PASS; single shared bucket |
| R8-09 | Private by default, credentials protected | config, fixed errors | repr/leak tests | PARTIAL: public-access check is operator-side (runbook) |
| R8-10 | Storage failures handled | error classes, retry path | failure matrix tests | PASS |
| R8-11 | Idempotent uploads, redelivery safe | deterministic key, unique run | redelivery test | PASS |
| R8-12 | Orphan reconciliation | `storage_reconcile` | reconcile tests | PASS (in-memory store); real server UNVERIFIED |
| R8-13 | Raw retention works | `retention_sweep_raw` | retention tests | PASS (in-memory store); real server UNVERIFIED |
| R8-14 | Record-version retention works | `retention_sweep_versions` | retention tests incl. advisory-lock wait | PASS |
| R8-15 | Deletion audited | audit rows | API and sweep tests | PASS |
| R8-16 | Lineage intact, Phase 7 invariants hold | design | Phase 7 suite in the 967; runbook queries changed | PASS; contiguity redefined |
| R8-17 | Encryption configured and verified | production start guard | guard tests | PARTIAL: no active self-test; SSE unverifiable on SeaweedFS and unverified on AWS |
| R8-18 | Migration up/down/up | 0010 | local run, CI step | PASS (local) |
| R8-19 | Docker integration verified | compose, E2E tests, manual steps | not run | UNVERIFIED |
| R8-20 | ruff, mypy, pytest, CI green | all | local through stage 5 | PASS (local); CI UNVERIFIED by me; stage 6 not run |
| R8-21 | Replay of retained documents | `worker/tasks/replay.py` | `test_replay_db.py`, real-S3 replay test | IMPLEMENTED; UNVERIFIED until run |
| R8-22 | Observability events | structlog events | none dedicated | PARTIAL: capture, deletion, reconcile, orphan, integrity and replay events exist; upload/download/delete per-object events are not complete; no metrics (Phase 12) |

## 15. Final phase status

**PARTIAL.** The implementation matches the approved plan and stages 1 to 5 are verified locally. The
phase can be called PASS once the stage 6 tests and the Docker check pass and are reported; real AWS S3
behaviour and the active encryption self-test remain explicitly outside this phase's evidence.

Per Section 70, the next phase (Phase 9, dashboard) is not started automatically. It inherits: the raw
document and record-version endpoints, download-as-attachment behaviour, the retention fields on
datasets, the audit events, and the open items above (CI confirmations, Docker runs, real metrics in
Phase 12, per-tenant credentials in Phase 13, provider deployment in Phase 16).
