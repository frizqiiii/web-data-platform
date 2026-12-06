"""Object key construction and validation (Phase 8, ADR-018 D1).

Keys are never built from user input: the only shape is
`orgs/<organization_id>/raw/<scrape_run_id>` (canonical lowercase UUIDs).
Every adapter validates the key it is given, so a bug elsewhere cannot
address another tenant's prefix or an arbitrary path.
"""

import re
import uuid

from packages.storage.errors import StorageKeyError

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_RAW_KEY = re.compile(rf"^orgs/(?P<org>{_UUID})/raw/(?P<run>{_UUID})$")
# Prefixes a listing may use: everything, one organization, or one org's raw area.
_PREFIX = re.compile(rf"^orgs/(?:{_UUID}/(?:raw/)?)?$")

MAX_KEY_LENGTH = 512


def raw_document_key(organization_id: uuid.UUID, scrape_run_id: uuid.UUID) -> str:
    return f"orgs/{organization_id}/raw/{scrape_run_id}"


def validate_object_key(key: str) -> str:
    if len(key) > MAX_KEY_LENGTH or _RAW_KEY.fullmatch(key) is None:
        raise StorageKeyError("object key is not a valid raw-document key")
    return key


def validate_prefix(prefix: str) -> str:
    if _PREFIX.fullmatch(prefix) is None:
        raise StorageKeyError("listing prefix is not an allowed raw-document prefix")
    return prefix


def parse_raw_document_key(key: str) -> tuple[uuid.UUID, uuid.UUID]:
    """(organization_id, scrape_run_id) of a valid key."""
    match = _RAW_KEY.fullmatch(key)
    if match is None:
        raise StorageKeyError("object key is not a valid raw-document key")
    return uuid.UUID(match["org"]), uuid.UUID(match["run"])
