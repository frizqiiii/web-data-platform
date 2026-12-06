"""In-memory ObjectStore for unit tests (Phase 8, ADR-017).

Same contract as the real adapter, plus test hooks: `fail_next` injects a
storage error into the next call of an operation; `corrupt` flips stored
bytes (simulating bit rot) without touching the recorded metadata.
"""

from packages.storage.errors import StorageError, StorageIntegrityError, StorageNotFound
from packages.storage.keys import validate_object_key, validate_prefix
from packages.storage.models import ListedObject, ListPage, ObjectInfo, StoredObject
from packages.storage.verify import check_read, sha256_hex

MAX_LIST_LIMIT = 1000


class InMemoryObjectStore:
    provider = "memory"

    def __init__(self, bucket: str = "memory") -> None:
        self.bucket = bucket
        self._objects: dict[str, tuple[bytes, str | None]] = {}
        self._faults: dict[str, list[StorageError]] = {}
        self.calls: list[str] = []

    # -- test hooks -------------------------------------------------------
    def fail_next(self, operation: str, error: StorageError, times: int = 1) -> None:
        self._faults.setdefault(operation, []).extend([error] * times)

    def corrupt(self, key: str, data: bytes) -> None:
        _, ctype = self._objects[key]
        self._objects[key] = (data, ctype)

    @property
    def keys(self) -> list[str]:
        return sorted(self._objects)

    def _enter(self, operation: str) -> None:
        self.calls.append(operation)
        queue = self._faults.get(operation)
        if queue:
            raise queue.pop(0)

    # -- ObjectStore ------------------------------------------------------
    async def put_object(
        self,
        key: str,
        body: bytes,
        *,
        content_type: str | None = None,
        sha256_hex: str | None = None,
    ) -> ObjectInfo:
        self._enter("put")
        validate_object_key(key)
        actual = _hash(body)
        if sha256_hex is not None and sha256_hex.lower() != actual:
            raise StorageIntegrityError("upload does not match the supplied SHA-256")
        self._objects[key] = (bytes(body), content_type)
        return ObjectInfo(key, len(body), content_type, actual)

    async def get_object(
        self,
        key: str,
        *,
        max_bytes: int,
        expected_sha256_hex: str | None = None,
    ) -> StoredObject:
        self._enter("get")
        validate_object_key(key)
        if key not in self._objects:
            raise StorageNotFound("object not found")
        data, ctype = self._objects[key]
        actual = check_read(data, max_bytes=max_bytes, expected_sha256_hex=expected_sha256_hex)
        return StoredObject(ObjectInfo(key, len(data), ctype, actual), data)

    async def head_object(self, key: str) -> ObjectInfo:
        self._enter("head")
        validate_object_key(key)
        if key not in self._objects:
            raise StorageNotFound("object not found")
        data, ctype = self._objects[key]
        return ObjectInfo(key, len(data), ctype, _hash(data))

    async def delete_object(self, key: str) -> None:
        self._enter("delete")
        validate_object_key(key)
        self._objects.pop(key, None)

    async def list_objects(
        self,
        prefix: str,
        *,
        limit: int = 1000,
        continuation_token: str | None = None,
    ) -> ListPage:
        self._enter("list")
        validate_prefix(prefix)
        limit = max(1, min(limit, MAX_LIST_LIMIT))
        keys = [
            k
            for k in sorted(self._objects)
            if k.startswith(prefix) and (continuation_token is None or k > continuation_token)
        ]
        page = keys[:limit]
        more = len(keys) > limit
        return ListPage(
            tuple(ListedObject(k, len(self._objects[k][0])) for k in page),
            page[-1] if more else None,
        )


def _hash(data: bytes) -> str:
    return sha256_hex(data)
