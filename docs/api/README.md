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
