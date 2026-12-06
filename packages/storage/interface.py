"""The object-store interface (Phase 8, ADR-017).

A small S3-subset. Everything the platform needs from storage is here, so
swapping the provider (AWS S3, SeaweedFS, Garage, ...) never touches
callers. All methods raise `packages.storage.errors.StorageError`
subclasses only.

Semantics every implementation must provide (the contract test suite in
apps/worker/tests/storage runs against each one):

* `put_object` verifies integrity (SHA-256 sent with the upload) and may
  overwrite the same key; writing the same key twice is safe (retries).
* `get_object` reads at most `max_bytes`, verifies `expected_sha256_hex`
  when given, and raises `StorageNotFound` for a missing key.
* `head_object` never reads the body.
* `delete_object` is idempotent: a missing key is not an error.
* `list_objects` is bounded (`limit`) and paginated by an opaque token.
"""

from typing import Protocol

from packages.storage.models import ListPage, ObjectInfo, StoredObject


class ObjectStore(Protocol):
    provider: str
    bucket: str

    async def put_object(
        self,
        key: str,
        body: bytes,
        *,
        content_type: str | None = None,
        sha256_hex: str | None = None,
    ) -> ObjectInfo: ...

    async def get_object(
        self,
        key: str,
        *,
        max_bytes: int,
        expected_sha256_hex: str | None = None,
    ) -> StoredObject: ...

    async def head_object(self, key: str) -> ObjectInfo: ...

    async def delete_object(self, key: str) -> None: ...

    async def list_objects(
        self,
        prefix: str,
        *,
        limit: int = 1000,
        continuation_token: str | None = None,
    ) -> ListPage: ...
