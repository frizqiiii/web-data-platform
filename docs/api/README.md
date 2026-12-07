# API Documentation

FastAPI auto-generates OpenAPI at `/docs` and `/openapi.json` once
the API is running. In Phase 0 this only describes `/health` and
`/ready` — meaningful API documentation grows alongside real domain
routes starting Phase 1.


## Schedules (Phase 6)

Recurring scraper runs. All routes need an authenticated session; mutations
need the CSRF header. Full table, roles and behaviour: `README.md` section 9
(Schedule API) and `docs/decisions/ADR-015-scheduler-design.md`.

- `POST/GET /api/v1/scrapers/{id}/schedules`, `GET /api/v1/schedules?organization_id=`
- `GET/PATCH/DELETE /api/v1/schedules/{id}`
- `POST /api/v1/schedules/{id}/pause`, `POST /api/v1/schedules/{id}/resume`

## Extraction rules on scrapers (Phase 7, ADR-016)

`POST /api/v1/projects/{id}/scrapers` and `PATCH /api/v1/scrapers/{id}` accept an
optional `configuration.extraction` object on **HTTP** scrapers (other engines
reject it):

```json
{"engine": "HTTP",
 "extraction": {"dataset_id": "<uuid>", "parser": "html",
                "record_selector": "div.product",
                "fields": {"sku": {"selector": ".sku"},
                           "link": {"selector": "a", "attr": "href"}}}}
```

JSON documents use `"parser": "json"`, `"record_path": "data.items"` and
`{"path": "id"}` rules. Field names must exist in the dataset's schema and the
dataset must belong to the scraper's own project. Invalid rules return **422**
with `detail: [{"path": "$.extraction.fields.x", "code": "unknown_field"}, ...]`
(paths and codes only, never submitted values). A dataset that is missing and
one that belongs to someone else both answer `dataset_not_found`.

## Datasets and extracted data (Phase 7, ADR-016)

- `POST/GET /api/v1/projects/{id}/datasets` (create: MANAGER; list: VIEWER, `limit`/`offset`)
- `GET/PATCH/DELETE /api/v1/datasets/{id}` (PATCH/DELETE: MANAGER)
- `GET /api/v1/datasets/{id}/records?key=&all_versions=&limit=&offset=`
- `GET /api/v1/runs/{id}/extraction`, `GET /api/v1/runs/{id}/validation-failures`

Create body: `{"name", "slug", "description", "schema_definition": {"fields": {...}, "key_fields": [...]}}`.
An invalid definition is **422** with `[{path, code}]`. Conflicts are **409**: slug taken,
project dataset limit (100), `key_fields` change once records exist, a schema change that
would invalidate a scraper's extraction rules (`detail.scraper_ids`), and deleting a dataset
that has records or is referenced by a scraper. Records are read-only over the API.

`PATCH /datasets/{id}` also accepts `version_keep_last` and `version_max_age_days` (integers >= 1, strict;
omitted = unchanged, `null` = keep all versions). They are only stored here; the sweep that applies
them is stage 5. A no-op write is not audited; the audit entry lists the changed field names.

## Raw documents (Phase 8, ADR-018)

- `GET /api/v1/runs/{id}/raw-document` (VIEWER): metadata only (`status`, `content_hash`,
  `content_length`, `content_type`, timestamps). Bucket and object key are never returned. 404 when
  the run is not visible or has no document.
- `GET /api/v1/raw-documents/{id}/download` (ANALYST): the bytes, through the API (no presigned
  URLs), verified against the stored SHA-256. Always `application/octet-stream` with
  `Content-Disposition: attachment`, `X-Content-Type-Options: nosniff`, a sandbox CSP and
  `Cache-Control: private, no-store`. Audited (`RAW_DOCUMENT_DOWNLOADED`).
- `DELETE /api/v1/raw-documents/{id}` (MANAGER, CSRF): AVAILABLE/MISSING -> DELETING -> object
  deleted -> DELETED tombstone (hash and length are kept). Idempotent (a second call is 204 and not
  audited again). Audited (`RAW_DOCUMENT_DELETED`).

Errors: **404** not visible/unknown (never 403 for another organization), **403** role too low,
**409** document still PENDING, **410** DELETING/DELETED/MISSING (a missing object moves the row to
MISSING), **502** hash mismatch (audited `RAW_DOCUMENT_INTEGRITY_FAILED`, fixed message, bytes never
sent), **503** storage unreachable/not configured/row from another bucket (fixed message).
A failed delete leaves the row in DELETING; repeating the call finishes it. The body is held in
memory while serving (bounded by the worker's capture cap of 5 MB).
