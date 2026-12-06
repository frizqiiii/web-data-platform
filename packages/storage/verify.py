"""Integrity helpers shared by every adapter (Phase 8, ADR-017).

The platform's own SHA-256 is the source of truth; no adapter relies on a
provider's checksum behaviour for reads.
"""

import base64
import hashlib
import hmac

from packages.storage.errors import StorageIntegrityError, StorageObjectTooLarge


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_b64(data_hex: str) -> str:
    """Base64 of the raw digest (the S3 `x-amz-checksum-sha256` format)."""
    return base64.b64encode(bytes.fromhex(data_hex)).decode("ascii")


def hex_from_b64(value: str) -> str | None:
    try:
        return base64.b64decode(value, validate=True).hex()
    except ValueError:
        return None


def check_read(data: bytes, *, max_bytes: int, expected_sha256_hex: str | None) -> str:
    """Enforce the size cap and the expected hash; return the actual hex digest."""
    if len(data) > max_bytes:
        raise StorageObjectTooLarge(f"object exceeds {max_bytes} bytes")
    actual = sha256_hex(data)
    if expected_sha256_hex is not None and not hmac.compare_digest(
        actual, expected_sha256_hex.lower()
    ):
        raise StorageIntegrityError("object content does not match its recorded SHA-256")
    return actual
