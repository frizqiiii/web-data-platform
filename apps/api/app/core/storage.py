"""Object-store dependency for the API (Phase 8, ADR-017/018).

`get_object_store` is a FastAPI dependency so tests swap in an in-memory
store with `app.dependency_overrides`. Returns None when no bucket is
configured; the endpoints then answer 503 instead of failing obscurely.
"""

from functools import lru_cache

from app.core.config import get_settings
from packages.storage import ObjectStore, S3ObjectStore


@lru_cache
def _build() -> ObjectStore | None:
    settings = get_settings()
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


def get_object_store() -> ObjectStore | None:
    return _build()
