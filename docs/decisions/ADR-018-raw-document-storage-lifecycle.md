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
