"""Builds the worker's object store from settings (Phase 8, ADR-017).

Module-level seam, like `build_engine_resolver`: tests monkeypatch
`worker.tasks.scrape.build_object_store` with an in-memory store. Returns
None when storage is not configured; the capture step then fails the run
loudly instead of dropping a document the scraper asked to keep.
"""

from functools import lru_cache

from packages.storage import ObjectStore, S3ObjectStore
from worker.core.config import get_worker_settings


@lru_cache
def build_object_store() -> ObjectStore | None:
    settings = get_worker_settings()
    if not settings.storage_bucket:
        return None
    access = settings.storage_access_key_id
    secret = settings.storage_secret_access_key
    return S3ObjectStore.from_settings(
        bucket=settings.storage_bucket,
        region=settings.storage_region,
        access_key_id=access.get_secret_value() if access else None,
        secret_access_key=secret.get_secret_value() if secret else None,
        endpoint_url=settings.storage_endpoint_url,
        force_path_style=settings.storage_force_path_style,
        encryption=settings.storage_encryption,
        kms_key_id=settings.storage_kms_key_id,
        provider=settings.storage_provider,
    )
