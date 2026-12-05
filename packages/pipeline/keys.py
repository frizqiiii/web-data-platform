"""Canonical serialization, content hashes and record keys (ADR-016).

content_hash = sha256 of canonical JSON of the normalized data: sorted
keys, compact separators, UTF-8, non-ASCII kept verbatim. Normalized data
holds only str/int/bool (numbers are decimal strings), so the encoding is
unambiguous and identical across Python versions.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from packages.pipeline.schema import DatasetSchema

MAX_RECORD_KEY_LENGTH = 512  # mirrors extracted_records.record_key String(512)


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def content_hash(data: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()


def source_hash(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def record_key(data: Mapping[str, Any], schema: DatasetSchema) -> str:
    """Key from `key_fields` (a JSON array, unambiguous for any values);
    without key fields the key is the content hash, so only exact duplicates
    collapse and no versions arise."""
    if not schema.key_fields:
        return content_hash(data)
    return canonical_json([data[name] for name in schema.key_fields])
