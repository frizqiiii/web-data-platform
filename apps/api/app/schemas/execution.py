"""Response schemas for job execution endpoints (Phase 5d, ADR-014).

Deliberately small surface: no `safe_response_headers`, no dead-letter
data and never a traceback. Ids are serialized as strings, consistent
with the other schemas.
"""

from datetime import datetime

from pydantic import BaseModel


class RunErrorResponse(BaseModel):
    category: str
    message: str
    retryable: bool


class RunResponse(BaseModel):
    id: str
    job_id: str
    target_id: str | None
    target_url: str
    attempt_number: int
    status: str
    engine: str
    final_url: str | None
    http_status: int | None
    content_type: str | None
    response_size_bytes: int | None
    duration_ms: int | None
    error: RunErrorResponse | None
    not_before: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


class JobResponse(BaseModel):
    id: str
    scraper_id: str
    project_id: str
    scraper_version: int
    status: str
    max_attempts: int
    requested_by: str | None
    started_at: datetime | None
    finished_at: datetime | None
    created_at: datetime


class ExecuteResponse(JobResponse):
    run_ids: list[str]
    # Runs whose queue message could not be sent (broker down). They stay
    # QUEUED and are recovered by the sweeper (ADR-013).
    undelivered_runs: int
    # True when an existing job was returned for this Idempotency-Key.
    idempotent_replay: bool
