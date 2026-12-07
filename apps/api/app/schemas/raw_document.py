"""Raw document response schema (Phase 8, ADR-018).

Metadata only. The bucket and object key are internal and never exposed.
"""

from datetime import datetime

from pydantic import BaseModel


class RawDocumentResponse(BaseModel):
    id: str
    scrape_run_id: str
    status: str
    content_hash: str
    content_length: int
    content_type: str | None
    storage_provider: str
    created_at: datetime
    stored_at: datetime | None
    retention_until: datetime | None
    deleted_at: datetime | None
