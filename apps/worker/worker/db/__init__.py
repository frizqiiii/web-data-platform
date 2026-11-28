"""Worker-side database access (Phase 5a, ADR-011).

The worker must not import `app.*` (ADR-008), so it cannot reuse the
API's ORM models or `execution_history_service`. This package is the
worker's own, deliberately thin data layer: SQLAlchemy Core table
definitions for the few tables the worker touches, plus the code that
turns a `scrape_runs` row into an `ExecutionContext`.

Nothing here imports FastAPI or `app.*`. Schema drift between these
definitions and the API's models is caught by unit tests (the only
place both sides are imported together).
"""
