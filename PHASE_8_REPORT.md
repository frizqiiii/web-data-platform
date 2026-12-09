# Phase 8 Report: Object Storage and Raw Document Retention

Status: **PARTIAL** (documentation reconciled 2026-12-09). Everything in the approved plan
(`PHASE_8_PLAN.md`, decisions 1 to 14) is implemented in six stages and merged to `main` (PRs #28 to
#34). Local evidence, from the maintainer's terminal on real PostgreSQL and Redis:

* ruff, ruff format and mypy (198 files) clean; 970 tests passed, 6 skipped (the skipped tests need a
  storage endpoint, see section 9).
* With SeaweedFS running (`STORAGE_TEST_ENDPOINT` set), the storage suites and the end-to-end suite
  (`apps/worker/tests/storage`, `test_capture_e2e.py`): 68 passed.
* One scripted Docker run with the real api, worker, PostgreSQL, Redis and SeaweedFS containers
  (2026-12-09): capture, metadata, download with matching SHA-256, expiry, retention sweep, 410.

The phase is PARTIAL, not PASS, because four requirements are not PASS: R8-20 (the GitHub Actions
results were not confirmed by me), R8-17 (the active encryption self-test was not built), R8-09 and
R8-22 (section 14). Behaviour on a real AWS S3 is UNVERIFIED. The gate is in section 15.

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

Delivered in a spike and six stages, each its own PR, all merged to `main` (PRs #28 to #34):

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
HTTP engine body retention, capture tests on real PostgreSQL (`test_raw_capture_db.py`: failure matrix,
redelivery, tenant), 32 API tests as run at stage 4 (role matrix, cross-tenant/IDOR, CSRF, suspended user, integrity, missing object, outage,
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
| stage 6 | ruff, format, mypy (198 files) clean; 970 passed, 6 skipped (no storage endpoint set); with `STORAGE_TEST_ENDPOINT` set, `apps/worker/tests/storage` + `test_capture_e2e.py`: 68 passed |
| docs | 2026-12-09: scripted Docker run, one run, PASS (section 10) |

The first stage 6 run had 7 failures, all in test code (a seeding helper reused one job for several runs
and violated `uq_scrape_run_job_target_attempt`; one replay test expected an unencoded record key). They
were fixed in the tests; no application code changed. The 6 skipped tests are the real-server tests of
`test_storage_contract.py` and `test_capture_e2e.py`; they ran in the separate 68-test run.

I (the assistant) could not run PostgreSQL, Celery or FastAPI in my sandbox; every result above comes
from the maintainer's terminal output. The numbers were measured on the code now in `main`; the later
commits only changed documentation.

## 10. Verification results

| Check | Result |
|---|---|
| Spike against SeaweedFS | 17 PASS, 0 FAIL, 2 INFO |
| Migration 0010 up/down/up, `alembic check` | PASS (local) |
| ruff, ruff format, mypy (198 files) | PASS (local, 2026-12-08) |
| pytest, default environment | PASS (local): 970 passed, 6 skipped; worker and API tests use the in-memory object store |
| Local SeaweedFS (storage suites, end-to-end: capture, API read and tamper detection, delete, retention sweep, orphan scan, replay) | PASS (local): 68 passed with `STORAGE_TEST_ENDPOINT` set |
| Docker real-worker run | PASS for one scripted run on 2026-12-09, see below; not a load, failure-injection or multi-container test |
| GitHub Actions | UNVERIFIED by me: the API was not reachable from my session. Seen once: the CI run of PR #34 failed ruff because an apply script had been committed (E501, E702); it was removed in `d248e01` and the PR was merged. The results of the runs after that were not shown to me |
| Real AWS S3 (SSE, checksums, deletes at scale) | UNVERIFIED: no AWS-compatible test was executed |
| Encryption self-test (D7) | NOT_IMPLEMENTED |
| Stale PENDING reconciliation on a real server | UNVERIFIED (covered with the in-memory store only; the orphan scan was run on SeaweedFS) |
| Multi-container scheduler (`--scale scheduler=3`) | UNVERIFIED (older gap) |

Docker run, 2026-12-09 (a script kept outside the repository, using the public API): register, organization,
project, dataset, scraper (`retain: always`), one public page; the run SUCCEEDED and created 1 record; the
document was AVAILABLE; the download carried `attachment`, `nosniff`, a sandbox CSP and `no-store`, and its
SHA-256 equalled `content_hash`; after `retention_until` was moved into the past, `retention_sweep_raw`
run in the worker container deleted the object; the download then answered 410 and the metadata said
DELETED. Earlier attempts the same day failed for local reasons only (`.env` without the `STORAGE_*`
block, the `storage` container stopped, selectors that did not match the page); they are in the runbook.

Commands used for the local SeaweedFS run (from the repository root; `DATABASE_URL` and `REDIS_URL` come
from `.env`, host port 5434 in the maintainer's setup):

```bash
docker compose up -d postgres redis storage
export DATABASE_URL=postgresql+asyncpg://platform:platform@localhost:5434/platform
export REDIS_URL=redis://localhost:6379/0
export STORAGE_TEST_ENDPOINT=http://127.0.0.1:8333
export STORAGE_TEST_ACCESS_KEY=platform STORAGE_TEST_SECRET_KEY=platform123
uv run pytest apps/worker/tests/storage apps/worker/tests/tasks/test_capture_e2e.py -q   # 68 passed
uv run pytest -q                                                                           # without the endpoint: 970 passed, 6 skipped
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
  the provider to confirm it (D7) is NOT IMPLEMENTED; SeaweedFS cannot do SSE at all, so encryption has
  not been observed working anywhere.
* Provider: everything was run on SeaweedFS. AWS S3 (SSE, checksum behaviour, IAM least privilege, Block
  Public Access, deletes at scale) is UNVERIFIED; the IAM policy in the runbook is an unverified example.
* The Docker evidence is one run on one public page; failure injection, several workers and several
  scheduler containers were not exercised.
* GitHub Actions results for the Phase 8 PRs were not confirmed by me.
* A development database shared with the test suite accumulates rows in other buckets; the worker logs
  them as `retention_bucket_mismatch` errors on every pass and skips them (by design, section 11).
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

None for the code. Closing the UNVERIFIED items needs the maintainer: the latest GitHub Actions runs on
`main`, and a real AWS account for the S3 items. Neither blocks Phase 9 technically; see section 15.

## 14. Traceability status

| ID | Requirement | Implementation | Evidence | Status |
|---|---|---|---|---|
| R8-01 | Backend selected and documented | ADR-017 | spike 17/0/2 | PASS (SeaweedFS); AWS S3 facts UNVERIFIED |
| R8-02 | Storage interface + S3 adapter | `packages/storage` | contract suite, real server | PASS |
| R8-03 | Local dev storage | compose `storage` | storage suites against it (68 passed), Docker run | PASS (SeaweedFS) |
| R8-04 | `raw_documents` metadata | migration 0010, model | up/down/up, drift tests | PASS |
| R8-05 | Capture integrated in worker | `execute_run` hook | `test_raw_capture_db.py` (in the 970), SeaweedFS end-to-end, Docker run | PASS (local) |
| R8-06 | SHA-256 verification | adapter, `verify.py` | integrity tests | PASS |
| R8-07 | Retrieval + access control | download endpoint | 32 API tests | PASS (local) |
| R8-08 | Tenant isolation | key guard, 404 policy | cross-tenant/IDOR tests | PASS; single shared bucket |
| R8-09 | Private by default, credentials protected | config, fixed errors | repr/leak tests | PARTIAL: public-access check is operator-side (runbook) |
| R8-10 | Storage failures handled | error classes, retry path | failure matrix tests | PASS |
| R8-11 | Idempotent uploads, redelivery safe | deterministic key, unique run | redelivery test | PASS |
| R8-12 | Orphan reconciliation | `storage_reconcile` | reconcile tests (in-memory store, real PostgreSQL); orphan scan on SeaweedFS | PASS; stale PENDING resolution on a real server and AWS S3 UNVERIFIED |
| R8-13 | Raw retention works | `retention_sweep_raw` | retention tests; SeaweedFS end-to-end sweep; Docker run | PASS (SeaweedFS); AWS S3 UNVERIFIED |
| R8-14 | Record-version retention works | `retention_sweep_versions` | retention tests incl. advisory-lock wait | PASS |
| R8-15 | Deletion audited | audit rows | API and sweep tests | PASS |
| R8-16 | Lineage intact, Phase 7 invariants hold | design | Phase 7 suite in the 970; runbook query corrected | PASS; version contiguity holds only for datasets never pruned (runbook) |
| R8-17 | Encryption configured and verified | production start guard | guard tests | PARTIAL: the guard exists; the active self-test is NOT IMPLEMENTED; SSE cannot be tested on SeaweedFS and is UNVERIFIED on AWS |
| R8-18 | Migration up/down/up | 0010 | local run; the CI step exists, its result is UNVERIFIED by me | PASS (local) |
| R8-19 | Docker integration verified | compose, E2E tests, manual steps | one scripted run, 2026-12-09 (section 10); 68 end-to-end tests on SeaweedFS | PASS for that one run; no multi-container, load or failure-injection run |
| R8-20 | ruff, mypy, pytest, CI green | all | local: ruff, format, mypy clean, 970 passed, 6 skipped | PARTIAL: local PASS; GitHub Actions UNVERIFIED (not PASS until the runs are confirmed) |
| R8-21 | Replay of retained documents | `worker/tasks/replay.py` | `test_replay_db.py` (in the 970); SeaweedFS replay test (in the 68) | PASS (local, SeaweedFS); manual task only, no API trigger; not part of the Docker run |
| R8-22 | Observability events | structlog events | none dedicated | PARTIAL: capture, deletion, reconcile, orphan, integrity and replay events exist; upload/download/delete per-object events are not complete; no metrics (Phase 12) |

## 15. Final phase status

**PARTIAL.** All six stages are implemented and merged, and the local and Docker evidence is in sections
9, 10 and 14. By the status rules a phase is PASS only when every requirement has its evidence, so:

| Requirement | Status |
|---|---|
| R8-01 to R8-08, R8-10 to R8-16, R8-18, R8-19, R8-21 | PASS (SeaweedFS and local evidence; AWS S3 UNVERIFIED where noted) |
| R8-09 public-access check is operator-side | PARTIAL |
| R8-17 encryption self-test | PARTIAL (NOT IMPLEMENTED self-test) |
| R8-20 CI | PARTIAL (local PASS, GitHub Actions UNVERIFIED) |
| R8-22 observability events | PARTIAL |

Gate: Phase 8 can be accepted as PASS when (1) the latest GitHub Actions runs on `main` are confirmed
green, and (2) the maintainer accepts R8-09, R8-17 and R8-22 as documented residual items or they are
implemented. Real AWS S3 behaviour stays UNVERIFIED either way; it is a provider-deployment item
(Phase 16). Nothing in Phase 9 depends on a code change in Phase 8.

Per Section 70, the next phase (Phase 9, dashboard) is not started automatically. It inherits: the raw
document and record-version endpoints, download-as-attachment behaviour, the retention fields on
datasets, the audit events, and the open items above (CI confirmations, Docker runs, real metrics in
Phase 12, per-tenant credentials in Phase 13, provider deployment in Phase 16).
