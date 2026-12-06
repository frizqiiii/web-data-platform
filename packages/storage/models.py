"""Plain data returned by an object store (Phase 8, ADR-017)."""

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class ObjectInfo:
    key: str
    content_length: int
    content_type: str | None
    # Hex SHA-256 when known (computed on put/get, or reported by the provider on head).
    sha256_hex: str | None


@dataclass(frozen=True, slots=True)
class StoredObject:
    info: ObjectInfo
    # Raw bytes of an untrusted document: kept out of repr and logs.
    body: bytes = field(repr=False)


@dataclass(frozen=True, slots=True)
class ListedObject:
    key: str
    size: int


@dataclass(frozen=True, slots=True)
class ListPage:
    objects: tuple[ListedObject, ...]
    next_token: str | None
