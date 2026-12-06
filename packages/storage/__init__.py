"""Object storage for raw documents (Phase 8, ADR-017/018).

A provider-neutral S3-subset interface (`ObjectStore`), an S3-compatible
adapter, and an in-memory fake for tests. Imported by apps/api and
apps/worker; no `app.*` / `worker.*` imports, no database.
"""

from packages.storage.errors import (
    StorageConfigError,
    StorageError,
    StorageIntegrityError,
    StorageKeyError,
    StorageNotFound,
    StorageObjectTooLarge,
    StoragePermissionDenied,
    StorageUnavailable,
)
from packages.storage.interface import ObjectStore
from packages.storage.keys import raw_document_key
from packages.storage.memory import InMemoryObjectStore
from packages.storage.models import ListedObject, ListPage, ObjectInfo, StoredObject
from packages.storage.s3 import S3ObjectStore

__all__ = [
    "InMemoryObjectStore",
    "ListPage",
    "ListedObject",
    "ObjectInfo",
    "ObjectStore",
    "S3ObjectStore",
    "StorageConfigError",
    "StorageError",
    "StorageIntegrityError",
    "StorageKeyError",
    "StorageNotFound",
    "StorageObjectTooLarge",
    "StoragePermissionDenied",
    "StorageUnavailable",
    "StoredObject",
    "raw_document_key",
]
