# Architecture Overview

This is the baseline architecture from the Master Engineering Prompt
(Section 4), unchanged in Phase 0.

```
                     ┌──────────────────────┐
                     │      Next.js         │
                     │      Dashboard       │   (skeleton only — Phase 9)
                     └──────────┬───────────┘
                                │
                                ▼
                     ┌──────────────────────┐
                     │       FastAPI        │
                     │   Modular Monolith   │   ← implemented in Phase 0 (health/ready only)
                     └──────────┬───────────┘
                                │
             ┌──────────────────┼──────────────────┐
             │                  │                  │
             ▼                  ▼                  ▼
        PostgreSQL           Redis            Object Storage (S3)
             │                  │
             │                  ▼
             │              Task Queue (Celery)
             │                  │
             │        ┌─────────┼─────────┐
             │        ▼         ▼         ▼
             │     Worker 1  Worker 2  Worker N   ← skeleton (ping task only) — Phase 0
             │        │         │         │
             │        └─────────┼─────────┘
             │                  ▼
             │          Scraping Engine            (Phase 3)
             │                  │
             │                  ▼
             │           Data Processing            (Phase 7)
             │                  │
             └──────────────────┘
                     Scheduler                       (Phase 6)
                         │
                         ▼
                       Queue
```

## Rules that constrain this architecture (see ADRs)

- Modular Monolith API + Distributed Workers is the default and is
  not to be silently converted to microservices (ADR-001).
- Celery + Redis is the queue baseline; task interfaces are written
  so a future broker swap doesn't require rewriting business logic
  (ADR-002).
- The dashboard never talks to Postgres/Redis/the scraping engine
  directly — only to the API.

## What exists after Phase 0

Only: FastAPI app with `/health` and `/ready`, a Celery worker that
can run a dummy `ping` task, a scheduler process that intentionally
fails fast (not implemented), Alembic wired to a real Postgres with
one baseline migration, and the Docker Compose topology for local
dev. No domain logic (users, organizations, projects, scrapers,
jobs, ...) exists yet — that begins Phase 1.

## Object storage and retention (Phase 8)

Raw response bodies are kept only for scrapers that opt in
(`configuration.storage.retain`). The bytes live in an S3-compatible bucket
(`packages/storage`, one object per scrape run); PostgreSQL holds the metadata
and is the source of truth (`raw_documents`: PENDING, AVAILABLE, DELETING,
DELETED tombstone, MISSING). Object storage and PostgreSQL never share a
transaction: the row is written first, the object second, and a reconciler
resolves what a crash leaves behind.

```
worker  fetch -> capture (PENDING row, upload) -> finish_run (AVAILABLE) ---> bucket
API     metadata / verified download / delete (tenant-scoped, audited) <----> bucket
scheduler -> maintenance queue -> retention_sweep_raw | retention_sweep_versions
                                  storage_reconcile (+ daily orphan scan)
worker  replay_raw_document (manual): stored bytes -> Phase 7 pipeline
```

Decisions: `ADR-017` (backend), `ADR-018` (lifecycle). Operations:
`docs/operations/README.md`.
