# ADR-018: Raw document storage and retention lifecycle

Status: accepted (Phase 8). Decisions #1 to #14 of `PHASE_8_PLAN.md` were
approved by the maintainer on 2026-12-06.

## Decisions

**D1. One object per scrape run, no deduplication.** Key
`orgs/{organization_id}/raw/{scrape_run_id}`; the adapter refuses any other
shape (`^orgs/<uuid>/raw/<uuid>$`), so a key can never be built from user
input. Metadata lives in `raw_documents` (one row per run).

**D2. Row before bytes.** The `PENDING` row is committed first, then the
object is uploaded, then the row becomes `AVAILABLE` in the same transaction
that finishes the run. A crash leaves a `PENDING` row (findable orphan), never
an untracked object. A reconciler resolves stale `PENDING` and `DELETING`
rows; a bounded daily prefix scan only reports unknown objects.

**D3. States.** `PENDING`, `AVAILABLE`, `DELETING`, `DELETED` (tombstone:
hash, length and timestamps stay), `MISSING` (object gone; downloads answer
410). Foreign keys are `RESTRICT`: a run or organization with retained
documents is never cascaded away silently.

**D4. Capture policy per scraper**, `configuration.storage =
{retain: off|on_failure|always, retention_days}`; default `off`. Platform
default retention 30 days, maximum 365. Hard delete by a worker sweep and by
`DELETE /raw-documents/{id}` (MANAGER).

**D5. Record-version retention per dataset** (`version_keep_last`,
`version_max_age_days`, both optional). The latest version of a key is never
deleted; older versions are hard-deleted in batches under the dataset
advisory lock. The Phase 7 invariant "versions are contiguous" becomes
"versions are unique and the latest exists"; the runbook query changes with
the stage that adds the sweep.

**D6. Access.** Metadata for VIEWER, download for ANALYST and above,
streamed through the API (no presigned URLs) with SHA-256 verification,
`attachment`, `nosniff` and a sandboxing CSP. Raw bodies are untrusted data.

**D7. Encryption.** Provider-side SSE (sse-s3/sse-kms) plus TLS, with a
startup self-test that refuses a production start without it; `none` only
for dev/CI (see ADR-017).

**D8. Replay** is a worker function that re-runs the pipeline on a stored
document; a first-class replay run is deferred.

## Stage 1 (this change)

Migration `0010`, `RawDocument` model, `datasets.version_keep_last` /
`version_max_age_days`, worker Core table `raw_documents`, drift tests. No
behaviour changes: nothing writes these tables yet. Downgrade of `0010`
refuses while `raw_documents` has rows or a dataset sets a retention field.

## Stage 3 (worker capture): implementation notes and deviations

Implemented as designed in D1 to D4, with these deliberate differences from
`PHASE_8_PLAN.md` (each smaller than what the plan proposed):

* **Capture runs after the pipeline, before the finishing transaction**, not
  before extraction. The body is held in a local variable, so `on_failure`
  decides on the run's final outcome (including a document the pipeline could
  not process). Cost: a crash during the pipeline loses the capture for that
  attempt; the run is retried as a new run anyway.
* **No hook combinator.** `finish_run` gained one parameter,
  `after_recorded`, which runs for any recorded outcome (the document is also
  marked AVAILABLE for a failed run); `after_success` is unchanged.
* **Failure semantics.** A storage failure turns a run that would have
  SUCCEEDED into a FAILED one (the scraper asked for the document):
  `StorageUnavailable` is `CONNECTION_FAILURE`, retryable, with the normal
  backoff; any other storage or metadata error is `INTERNAL_ERROR`, not
  retryable; storage not configured is `VALIDATION_ERROR`. It never masks a
  run that already failed. If only the AVAILABLE bookkeeping fails, the run
  keeps its real outcome and the document stays PENDING for the reconciler.
  A dedicated `STORAGE_ERROR` category would need a migration and was not
  added.
* **Engine.** The HTTP engine keeps the body when capture is on: for every
  status with `always`, and for non-2xx (or 2xx with extraction) with
  `on_failure`. A body over the 5 MB cap is simply not kept and never fails the
  run (`raw_capture_skipped`); extraction keeps its strict cap unchanged.
* **Encryption self-test (D7) is PARTIAL.** The worker refuses to load its
  settings in production with a bucket and `storage_encryption=none`. The
  active probe (write a test object and read back its reported encryption)
  is not implemented: the key guard allows only raw-document keys and
  SeaweedFS cannot report encryption, so it can only be verified on AWS S3.

## Stage 4 (API): implementation notes

* Download and delete go through `services/raw_document_service.py`. The database is committed
  between the state change and the storage call, so no transaction spans network I/O.
* Download serves only AVAILABLE rows; the bytes are read with `max_bytes = content_length` and
  `expected_sha256_hex = content_hash`. A row whose bucket differs from the configured one is never
  read (503). A missing object moves the row to MISSING.
* Delete locks the row (`FOR UPDATE`), moves it to DELETING, commits, deletes the object (already
  absent counts as deleted), then writes the DELETED tombstone. A storage failure increments
  `deletion_attempts`, leaves DELETING and answers 503; the stage 5 sweeper finishes such rows.
* Downloads are not streamed chunk by chunk: the adapter reads the object whole (<= 5 MB cap).
* Settings: the API gets the same `STORAGE_*` variables and production encryption guard as the worker.
* Status: authored without PostgreSQL/FastAPI in the sandbox; **UNVERIFIED** until the integration
  tests run locally and in CI.

## Stage 5 (retention and reconciliation): implementation notes

* Raw sweep: one row per transaction. The row is locked (`FOR UPDATE SKIP LOCKED`), set DELETING,
  the object is deleted while the lock is held, then the row becomes DELETED. A failure increments
  `deletion_attempts` and the row is skipped for the rest of the pass; after `raw_delete_max_attempts`
  (5) it stays DELETING and is logged on every pass. An absent object counts as deleted.
* Version sweep: a historical version is deleted only if no rule keeps it (rank 1 is always kept;
  `version_keep_last` keeps ranks <= N; `version_max_age_days` keeps rows newer than the limit; with both
  rules a version kept by either survives). It takes the extraction writer's advisory lock, so a sweep and
  an extraction of the same dataset never interleave. One audit row per batch (counts and version range).
  `worker/db/retention.py` is the only worker module that deletes `extracted_records`
  (drift-tested).
* Reconcile: only provable cases are resolved automatically (see the operations runbook). The bucket
  scan is report-only; unknown objects are never deleted.
* The scheduler got a generic list of periodic tasks (`scheduler/periodic.py`); the ADR-013 sweeper
  trigger is unchanged. Task names are duplicated in the scheduler and drift-tested.
* Deviation from the plan: no separate retention-pass audit row for reconcile; the raw sweep writes one
  system-level `RAW_DOCUMENTS_EXPIRED` row (organization NULL, counts only) per pass that deleted something.
* Status: authored without PostgreSQL/Celery in the sandbox; **UNVERIFIED** until the integration tests
  run locally and in CI. Not exercised: real AWS S3 deletes, bucket scans at scale.

## Stage 6 (replay, end-to-end tests, close-out): notes

* **D8 implemented as decision 13A**: `worker.tasks.replay.replay_raw_document` (manual trigger, no
  API, no scheduler) re-runs `prepare_extraction` + `store_extraction` over the stored, SHA-256-verified
  bytes with the scraper's CURRENT rules. No new run type, no schema change.
* Rules: AVAILABLE documents only (in the configured bucket); the run must have no `run_extractions`
  row (it has one per run, so a run is replayed at most once; a concurrent second replay loses on the
  primary key); the document's organization must match the run's; the scraper must be ACTIVE and have
  extraction rules. The scraper VERSION may differ from the job's snapshot (that is why one replays);
  the records carry the current version. Outcomes are values, never exceptions (see the module).
* The run's status is NOT rewritten. **Consequence for the Phase 7 invariant** "an extraction summary
  exists only for a SUCCEEDED run": a replayed FAILED run now has one. Replays are audited
  (`RAW_DOCUMENT_REPLAYED`), so the runbook check was changed to list non-SUCCEEDED summaries
  that have no such audit row. A first-class replay run (decision 13B) remains future work.
* Not built (explicit): an API endpoint to trigger a replay; replay across organizations (impossible
  by the tenant guard); per-scraper retention for promoted PENDING documents; the active encryption
  self-test of D7 (the production start guard exists, the probe against the provider does not).
* Status: replay and the real-S3 end-to-end tests are authored; **UNVERIFIED** until run locally
  (`STORAGE_TEST_ENDPOINT` set) and in CI.
