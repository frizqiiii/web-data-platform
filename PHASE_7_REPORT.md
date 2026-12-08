# Phase 7 Report: Data Pipeline

Status: **PASS** for the Phase 7 acceptance criterion ("Data integrity tests
pass"), with the `UNVERIFIED` / `PARTIAL` items in sections 10, 12 and 14
stated explicitly. Open confirmations: the GitHub Actions run of each stage
PR and of `main` (section 10), and a Docker run with a real worker that
stores extracted records.

## 1. Objective

Master Engineering Prompt, Phase 7: turn a fetched document into validated,
normalized, de-duplicated, versioned records, and make that storage safe under
concurrency, retries and redelivery. Acceptance: **data integrity tests pass.**
Design: `docs/decisions/ADR-016-data-pipeline.md`.

## 2. Requirements

Parse, validate, normalize, de-duplicate and version extracted data; keep
lineage (run, scraper version, target, source hash, schema version); record
validation failures without leaking values; tenant isolation on every read;
no live-website dependency in tests (Section 79).

## 3. Implemented

Delivered in six stages, each its own PR:

1. Tables `datasets`, `extracted_records`, `record_validation_failures`,
   `run_extractions`; models; migration 0009; ADR-016.
2. `packages/pipeline`: typed field-spec schema, HTML (bs4 + `html.parser`)
   and JSON extraction, normalization, record keys, content hashes, version
   planning, hostile-input limits.
3. HTTP engine returns the body only when the scraper has extraction rules;
   `configuration.extraction` is validated at write time against the dataset.
4. Worker: processing in a thread, then storage in the SAME transaction as
   the RUNNING to SUCCEEDED transition (`after_success` hook).
5. Dataset CRUD API, records read API, per-run extraction and failure reads.
6. This report, the runbook section, documentation sync.

Key decisions (ADR-016): RAW documents stay in memory (only sha256 and length
are recorded; storage is Phase 8); record versions are immutable (same
content = unchanged, changed = version + 1, A to B to A = 3 versions); the
schema is a typed field spec (no regex, no `$ref`).

## 4. Files created

- `docs/decisions/ADR-016-data-pipeline.md`
- `packages/pipeline/{__init__,errors,schema,extraction,parse,normalize,keys,process}.py`
- `apps/api/app/models/{dataset,extracted_record,record_validation_failure,run_extraction}.py`
- `migrations/versions/0009_phase7_data_pipeline.py`
- `apps/api/app/services/{extraction_config_service,dataset_service}.py`
- `apps/api/app/schemas/dataset.py`, `apps/api/app/modules/datasets/{__init__,router}.py`
- `apps/worker/worker/db/extraction.py`, `apps/worker/worker/processors/{__init__,extraction}.py`
- Tests: `apps/worker/tests/pipeline/test_pipeline_{schema_config,parse,normalize,process}.py`,
  `apps/worker/tests/engines/http/test_http_engine_body.py`,
  `apps/worker/tests/tasks/test_extraction_pipeline_db.py`,
  `apps/api/tests/integration/{test_extraction_config_endpoints,test_dataset_endpoints}.py`
- `PHASE_7_REPORT.md`

## 5. Files modified

- `apps/api/app/api/deps.py` (`require_dataset`, `require_dataset_role`),
  `main.py`, `models/__init__.py`, `modules/scrapers/router.py`,
  `schemas/scraper_configuration.py` (`HttpEngineConfig.extraction`)
- `apps/worker/worker/{core/execution,db/tables,db/writes,engines/http/engine,tasks/scrape}.py`
- `apps/api/tests/unit/{test_execution_history,test_scraper_configuration,test_worker_db_drift}.py`
- `pyproject.toml` (`beautifulsoup4`, `extend-immutable-calls`), `uv.lock`
- `README.md`, `docs/api/README.md`, `docs/operations/README.md`

## 6. Database changes

Migration `0009`: four tables, all carrying a denormalized `organization_id`.

- `datasets`: unique `(project_id, slug)`; `schema_version`.
- `extracted_records`: immutable rows; unique `(dataset_id, record_key,
  version)`; no unique on `content_hash`; CHECKs on hash length, positive
  version and schema version, `data` is a JSON object. Pointers to run,
  scraper and target are ON DELETE SET NULL so records outlive them.
  Deleting a dataset removes its records and failures but not the run.
- `record_validation_failures`: `record_index` and `errors` (paths and
  codes only).
- `run_extractions`: one summary per run, with a CHECK that
  found = invalid + duplicate + unchanged + created + updated.

A unit test replays the migrations and compares them with the ORM models;
`test_worker_db_drift.py` compares the worker's Core tables and constants.

## 7. API changes

All under `/api/v1`. Reads need VIEWER; create, update and delete need
MANAGER; mutations need CSRF. Anything the caller cannot see is 404.

| Method | Path |
|---|---|
| POST, GET | `/projects/{id}/datasets` |
| GET, PATCH, DELETE | `/datasets/{id}` |
| GET | `/datasets/{id}/records` (`key`, `all_versions`, `limit`, `offset`) |
| GET | `/runs/{id}/extraction`, `/runs/{id}/validation-failures` |
| (existing) | scraper create/patch accept `configuration.extraction` (HTTP only) |

Conflicts (409): slug taken, 100 datasets per project, `key_fields` change
once records exist, a schema change that would invalidate a scraper's
extraction rules, deleting a dataset that has records or is used by a scraper.

## 8. Tests added

Suite size: 468 at the end of Phase 6, 744 now (+276). Per stage as reported
by the maintainer's local runs: 472, 646, 686, 721, 744.

| Area | Module | Notes |
|---|---|---|
| Schema/config | `test_pipeline_schema_config.py` | field specs, key fields, extraction rule validation |
| Parse | `test_pipeline_parse.py` | HTML/JSON, hostile inputs, limits, timeout budget |
| Normalize | `test_pipeline_normalize.py` | numbers, dates, URLs, enums, ASCII digits only |
| Process | `test_pipeline_process.py` | batch counters, duplicates, version planning |
| Engine | `test_http_engine_body.py` | body retained only when needed, 5 MB cap |
| Config API | `test_extraction_config_endpoints.py` | project scope, identical 422 for missing/foreign dataset |
| Worker integrity | `test_extraction_pipeline_db.py` | 29 tests on real PostgreSQL |
| Dataset API | `test_dataset_endpoints.py` | 23 tests: RBAC, IDOR, locks, audit, reads |
| Drift | `test_worker_db_drift.py` | worker tables/constants vs API models |

The 29 integrity tests cover: lineage, rerun creates nothing, changed content
adds one version, A to B to A, invalid records stored without values, in-batch
duplicates, failure cap with exact counts, counter balance, unusable document
and missing/foreign dataset, schema change during processing (retryable),
storage failure rolls back the run status too, redelivery never stores twice,
concurrent runs and many concurrent writers keep versions contiguous, record
survival after target deletion, and DB constraint rejections.

## 9. Tests executed

Locally on Python 3.14 against PostgreSQL 16 and Redis 7 (Docker), host
PostgreSQL port 5434. CI runs Python 3.12.

## 10. Verification results

| Check | Result |
|---|---|
| `ruff check`, `ruff format --check` | PASS (220 files) |
| `mypy apps/` | PASS (171 source files) |
| `alembic upgrade`, `check`, `downgrade`, `upgrade` (stage 1) | PASS |
| `pytest` (full suite) | PASS: 744 passed (stage 5 head, local) |
| CI, stage 1 | PASS: reported green by the maintainer before merge |
| CI, stages 2 to 5 and `main` afterwards | UNVERIFIED by the report author: merged by the maintainer; confirm the runs |
| Docker end to end: a real worker storing extracted records | UNVERIFIED (not run); the integrity tests use scripted engine adapters (SSRF protection blocks loopback) with real pipeline, worker write path and PostgreSQL |
| Concurrency tests repeated for flakiness | PASS: `test_extraction_pipeline_db.py` 5 consecutive local runs, 29 passed each (about 10.7 s per run); not repeated under CI or on a loaded machine |

Fixes found during validation:

- Unicode digits were accepted as numbers; number and date parsing is ASCII only.
- A datetime near year 9999 raised `OverflowError`; it is now `out_of_range`.
- Nested-record extraction was O(n squared); text is extracted lazily and an
  extraction time budget (`max_extract_seconds`, 10 s) raises `PARSE_TIMEOUT`.
- Dataset tests initially used a non-required key field; the schema correctly
  rejects that (`key_must_be_required`). The test was wrong, not the API.

## 11. Security findings

- Tenant isolation: dataset, record and run routes return 404 for non-members,
  identical to unknown ids (tested per route). Tenant ids come from the
  verified project, never from the body (tested). Worker reads load the
  dataset scoped by organization and project.
- A scraper can only reference a dataset of its own project (checked on
  write and again by the worker at run time).
- Validation failures and audit metadata contain paths, codes, ids and
  numbers, never record values or schema contents (tested).
- Stored `data` contains scraped values and is readable by any VIEWER of the
  organization; there is no per-field redaction.
- Hostile input limits: 5 MB parse size, 1000 records, 10k characters per
  field, 10 s extraction budget, no regex in schemas or rules.
- A bounded concurrency model: one advisory lock per dataset plus
  `FOR SHARE` on the dataset row; schema changes take `FOR UPDATE`.

## 12. Known limitations

- Raw documents are not retained; a failed or surprising parse cannot be
  replayed (Phase 8).
- Residual DoS: a 5 MB deeply nested document takes about 9 s to build the
  parse tree, and that step cannot be interrupted; the time budget applies
  to extraction after it. A process-level time limit is Phase 13.
- Every version is kept; no retention or deletion of records through the API
  (Phase 8). Deleting a dataset is refused while records exist.
- HTML and JSON only; no XML/CSV sources, no JavaScript rendering (browser
  engine is a stub). Naive datetimes are taken as UTC; no timezone database;
  currency symbols are not guessed.
- Records are read with limit/offset and no total count; the latest-per-key
  query (`DISTINCT ON`) uses the unique index but was not benchmarked on
  large datasets.
- No record export, search or filtering by field value.
- Dataset slug is immutable; at most 100 datasets per project.
- Older gaps remain: browser/Scrapy engines are stubs, no real
  `CredentialProvider`, the example.com integration test depends on a live
  site, no DLQ read endpoint, object storage decision (Phase 8).

## 13. Blockers

None for Phase 7.

## 14. Traceability status

| Requirement | Implementation | Evidence | Status |
|---|---|---|---|
| Parse HTML/JSON | `packages/pipeline/parse.py` | `test_pipeline_parse` | PASS (HTML, JSON only) |
| Validate against a schema | `schema.py`, `process.py` | schema and process tests | PASS |
| Normalize | `normalize.py` | `test_pipeline_normalize` | PASS |
| De-duplicate | `keys.py`, `plan_versions`, in-batch rules | process and DB tests | PASS |
| Versioned, immutable storage | `extracted_records`, `store_extraction` | A to B to A, concurrent writers | PASS |
| Atomic with run completion | `after_success` in `finish_run` | rollback test | PASS |
| Lineage | record columns | `test_success_stores_records_with_full_lineage` | PASS |
| Failures without values | `record_validation_failures` | value-free tests | PASS |
| Tenant isolation | scoped queries, 404 policy | IDOR tests, foreign dataset tests | PASS |
| **Acceptance: data integrity tests pass** | as above | 744 passed locally on real PostgreSQL | PASS (local); CI of stages 2 to 5 UNVERIFIED |
| Raw document retention | none in Phase 7 | ADR-016 D1 | NOT IMPLEMENTED (Phase 8) |
| Docker real-worker run | none | not run | UNVERIFIED |

## 15. Final phase status

**PASS** against the acceptance criterion, verified by tests on real
PostgreSQL and Redis. Not claimed: CI results for stages 2 to 5, a Docker
run of the worker storing real extracted records, and raw document retention. None of them is
needed to meet the acceptance criterion; each is listed so it is not mistaken
for verified. The runbook contains a manual Docker check to close the second.

Per Section 70, the next phase is not started automatically.

## Note added in Phase 8

The contiguity check in the runbook now applies only to datasets without a version retention rule, and
the "extraction summary without a succeeded run" check excludes runs whose document was replayed
(`RAW_DOCUMENT_REPLAYED` audit row). Raw document retention (previously NOT IMPLEMENTED) is Phase 8.
No Phase 7 result above was changed.
