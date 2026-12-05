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
