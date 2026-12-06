# ADR-016: Data pipeline (extraction, validation, normalization, deduplication, versioning)

Status: accepted (Phase 7). Decisions D1 to D4 were approved by the
maintainer on 2026-12-05; the defaults below were stated alongside them.

## Context

Phase 7 turns a fetched document into stored, typed, de-duplicated
records: RAW, PARSED, VALIDATED, NORMALIZED, DEDUPLICATED, STORED
(Master Prompt Sections 19 to 23). Starting state, found by audit:

* The HTTP engine streams the response body only to count bytes
  (`_drain_with_limit`) and discards it; `ExecutionResult` carries no
  content. There is no RAW to process yet.
* No `datasets`, `extracted_records` or `raw_documents` tables, and no
  extraction rules in `Scraper.configuration`.
* Object storage and raw document storage belong to Phase 8, and the MinIO
  upstream images are withdrawn (backend decision deferred to Phase 8).

## Decisions

**D1. RAW stays in memory in Phase 7.** The HTTP engine returns the body in
`ExecutionResult` only when the scraper has extraction configured (otherwise
it still drains and discards). The pipeline runs inside the same worker task
that fetched it. Only the SHA-256 and length of the raw document are
recorded (`run_extractions.source_content_hash/length`, copied onto each
record). Phase 8 adds `raw_documents` and object storage and attaches them
through `source_content_hash`. The body field is excluded from `repr`, logs
and persistence. *Rejected:* raw bytes in PostgreSQL now (pulls Phase 8 scope
here and bloats the database).

**D2. Records are immutable versions.** For one (dataset, record key):
first sight is version 1; identical content to the latest version is a no-op
("unchanged"); different content is a new row, version + 1. Current is the
highest version per key. Unique (dataset, key, version) is the integrity
backstop for concurrent writers; there is deliberately no unique on
content hash (A to B to A must be three versions). Satisfies Section 22
(no duplicates from repeated runs, retries are safe) and Section 23
(history and lineage per version). *Rejected:* one overwritten row (loses
history).

**D3. Dataset schemas are a small typed field specification**, not JSON
Schema: fields with `type` (string, integer, number, boolean, date,
datetime, url), `required`, `max_length`, `enum`, plus `key_fields`. No
regular expressions and no `$ref`, so untrusted definitions cannot cause
ReDoS or reference tricks; no new dependency; normalization is defined per
type. *Rejected:* full JSON Schema.

**D4. HTML is parsed with beautifulsoup4 + the stdlib `html.parser`**
(CSS selectors through soupsieve). Pure Python, identical on Python 3.12
(CI, Docker) and 3.14 (local), no XML external-entity surface. JSON uses a
small own path syntax (no dependency). Slower than lxml or selectolax, so a
parse-size cap applies. *Rejected:* lxml or selectolax (C extensions,
uncertain 3.14 wheels, larger attack surface).

## Defaults stated with the decisions

* Extraction rules live in `Scraper.configuration["extraction"]` (HTTP
  engine only), an additive field under ADR-005: dataset reference, parser
  (`html` or `json`), record selector, field rules. The dataset reference is
  checked at write time (same project, same organization) and again by the
  worker at run time.
* Limits, all configurable with safe defaults: `max_parse_bytes` 5 MB,
  `max_records_per_run`, maximum nesting depth and string length per field.
  Rules never contain regular expressions.
* ENRICHED (Section 19) is **not implemented**: there is no enrichment source,
  and a pass-through stage would be fake completeness. Recorded as a known
  gap, not silently dropped.
* Atomicity: records, validation failures and the `run_extractions` summary
  are written in the SAME transaction that finishes the run (ADR-013). A run
  is SUCCEEDED with output if and only if that data exists. A processing
  failure fails the run with category `PARSER_FAILURE` (non-retryable) and
  stores nothing.
* Validation failures are tracked in `record_validation_failures` as field
  paths and stable error codes only, never values. At most 100 rows per run;
  exact counts are always in `run_extractions`, with `failures_truncated`.
* Canonical hashing: SHA-256 of canonical JSON (sorted keys, UTF-8, no
  whitespace, decimals as strings). `record_key` is built from the dataset's
  `key_fields`; without key fields it equals the content hash, so only exact
  duplicates are suppressed and no versions arise.
* Duplicate keys inside one batch: the first occurrence wins. An identical
  repeat counts as `records_duplicate`; a repeat with different content is
  an invalid record (`duplicate_key_conflict`) so every record falls into
  exactly one counter.
* Normalization is deterministic and pure: Unicode NFC, whitespace
  collapsing, ASCII digits only, ISO 8601 dates normalized to UTC (naive
  values are taken as UTC; no timezone database is used), canonical URLs
  (resolved against the final URL, http/https only, credentials rejected),
  and `number` fields stored as canonical decimal strings so no precision is
  lost. A per-field `decimal_separator` handles "1.234,50". Currency
  symbols are deliberately NOT guessed at: isolate the number with the
  selector.

## Hostile-input limits (stage 2)

Scraped pages are untrusted. `Limits` bounds: document size (5 MB),
records per document (1000), characters read per field (10 000), and a
wall-clock budget for the extraction loop (`max_extract_seconds`, 10 s;
nested records re-scanned per field are otherwise O(n^2)). Field text is
read lazily and stops at the cap. JSON depth overflow and malformed input
are `ParseError`s, never crashes.

Known residual: building the parse tree for an extreme nesting bomb at the
size cap takes several seconds on a laptop (measured 9 s for ~5 MB of
nested tags). The tree build cannot be interrupted from pure Python, so the
worker (stage 4) must run processing under the task time limit.

## Data model (migration 0009)

| Table | Purpose |
|---|---|
| `datasets` | typed target; `schema_definition`, `schema_version` (bumped on change) |
| `extracted_records` | immutable versions with lineage columns |
| `record_validation_failures` | invalid records, paths and codes only |
| `run_extractions` | one summary row per run |

`run_extractions` counters partition the batch, enforced by a CHECK:
`found = invalid + duplicate + unchanged + created + updated`.

Lineage (Section 23), per record: `extracted_at`, `scraper_version`,
`scrape_run_id` (the prompt's "target run"), `target_id`, `schema_version`,
`source_content_hash`. Pointers to runs, scrapers and targets are SET NULL on
delete so records outlive them; the snapshot columns keep the facts.

Deviations from the master prompt data-model sketch: `extracted_records` has
no `updated_at` (rows are immutable), `scrape_run_id` replaces
`target_run_id`, and the link to a `raw_documents` row is deferred to
Phase 8.

## Boundaries

Pure pipeline code lives in `packages/pipeline/` (parse, validate,
normalize, key and hash). The API uses it to validate dataset schemas and
extraction rules at write time, the worker uses it to process documents, and
neither imports the other (ADR-008, ADR-011). The worker gets its own thin
SQLAlchemy Core definitions of the new tables, guarded by drift tests, as in
ADR-011 and ADR-015.

## Worker flow (stage 4)

After a successful fetch of a scraper with `configuration["extraction"]`,
`execute_run` calls `worker.processors.extraction.prepare_extraction` (load
the dataset scoped to the run's organization AND project, re-validate the
rules against the dataset's CURRENT schema, run the pure pipeline in a worker
thread). Nothing is written there. The result is either a `PreparedExtraction`
or a FAILED result that keeps the fetch metadata and drops the body.

Storage happens inside `finish_run` through an `after_success` hook, in the
SAME transaction that moves the run RUNNING to SUCCEEDED
(`worker.db.extraction.store_extraction`):

1. `pg_advisory_xact_lock(dataset)` serializes writers of one dataset, so two
   concurrent runs cannot both choose version N+1 for a key; the unique
   constraint (dataset, key, version) stays as the backstop.
2. The dataset row is locked FOR SHARE and its `schema_version` compared with
   the one the pipeline validated against; a mismatch raises `DatasetChanged`.
3. Latest versions are read, `plan_versions` decides created/updated/
   unchanged, new versions, validation failures (capped) and the
   `run_extractions` summary are inserted.

If anything raises, the transaction rolls back (the run is still RUNNING and
nothing is stored) and the run is then finished as FAILED in a fresh
transaction: `DatasetChanged` as VALIDATION_ERROR **retryable** (a new attempt
re-reads the dataset), any other storage error as INTERNAL_ERROR (not
retryable, safe traceback, dead-lettered). The `after_success` hook only runs
when this call performed the RUNNING to SUCCEEDED transition, so redelivered
messages and sweeper-reclaimed runs can never store twice.

Outcomes:

| Situation | Run | Category |
|---|---|---|
| records stored (even if some are invalid) | SUCCEEDED | none |
| document unusable: no records, malformed, over a cap | FAILED | PARSER_FAILURE, not retryable |
| dataset missing/foreign, rules no longer fit the schema | FAILED | VALIDATION_ERROR, not retryable |
| dataset changed during processing | FAILED, retry queued | VALIDATION_ERROR, retryable |
| storing failed | FAILED | INTERNAL_ERROR, not retryable |

A document whose records are ALL invalid is a SUCCEEDED run: the fetch and
processing worked, and `run_extractions` plus `record_validation_failures`
say exactly what was wrong. "No records found at all" is a PARSER_FAILURE,
because that is what a changed page layout looks like and it must be loud.

Known limits: the pipeline runs in a thread, which Celery's soft time limit
cannot interrupt (the existing soft-limit path still marks the run
retryable-failed); records and validation failures are inserted in chunks of
500 rows inside the single transaction.

## Stages

1. This ADR, tables, models, migration 0009, replay test.
2. `packages/pipeline`: parsers, validation, normalization, keys, hashes and
   version planning (done: stage 2).
3. Engine returns the body when extraction is configured; extraction config
   schema and validation in the API (done: stage 3). The retained body is
   capped at 5 MB (`EXTRACTION_MAX_BODY_BYTES`, drift-tested against the
   parser cap); a larger 2xx response fails the run as RESPONSE_TOO_LARGE.
   Only 2xx bodies are retained, and `ExecutionResult.body` is excluded from
   repr/equality so it cannot reach a log line. Write-time validation is
   project-scoped: a scraper can only reference a dataset of its own project.
   Known gap: changing a dataset's schema later (stage 5) does not re-validate
   scrapers that reference it; the worker re-validates at run time (stage 4).
4. Worker processing and atomic storage with `finish_run`; data integrity
   tests on real PostgreSQL (done: stage 4, see "Worker flow" below).
5. Dataset API (create, read, update, delete) and a read API for records,
   with RBAC, tenant scope and IDOR tests (done: stage 5, see "Dataset API"
   below).
6. Documentation, `PHASE_7_REPORT.md`, runbook (done: stage 6). The Docker
   run with a real worker was not performed; the runbook has the manual
   check and the report lists it as UNVERIFIED.

## Dataset API (stage 5)

* Create, update and delete need MANAGER; reads need VIEWER. A dataset or run
  the caller cannot see is a 404 (unknown and foreign ids are
  indistinguishable). Tenant ids always come from the verified project.
* `slug` is immutable. A changed `schema_definition` bumps `schema_version`
  by one; name/description edits and identical definitions do not, and a
  no-op update writes no audit row.
* Updates lock the dataset row `FOR UPDATE`, which serializes against the
  worker's `FOR SHARE` (see "Worker flow"). Two refusals (409): changing
  `key_fields` once records exist (every old record would re-appear as
  version 1 under a new key), and a schema that makes a scraper's stored
  extraction rules invalid (the response lists the scraper ids). This closes
  the stage 3 known gap at write time; the worker still re-validates at run
  time.
* Delete is refused (409) while records exist or a scraper references the
  dataset. Records are never deleted through the API (retention: Phase 8).
* Records: `GET /datasets/{id}/records` returns the latest version per key
  (`DISTINCT ON`), or every version with `all_versions=true`; `key` filters
  one key; `limit` (max 200) and `offset` apply to the rows returned.
* Per run: `GET /runs/{id}/extraction` (counters, source hash/length; 404 if
  the run has none) and `GET /runs/{id}/validation-failures` (paths and
  codes only, ordered by `record_index`).
* Audit: DATASET_CREATED / UPDATED / DELETED with ids, slug, version and
  changed field names; never schema contents or record values.
* Limit: 100 datasets per project.

## Consequences

* Raw documents are not retained until Phase 8; a failed or surprising parse
  cannot be replayed from storage in Phase 7.
* Every version is kept, so storage grows with churn. Retention belongs to
  Phase 8.
* The "current record" query is a per-key maximum over versions; an
  `is_current` flag may be added if profiling shows a need.
* Schema evolution is explicit: changing `schema_definition` bumps
  `schema_version`; existing records keep the version they were validated
  against.
