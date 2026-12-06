"""Storage errors (Phase 8, ADR-017).

The adapter translates every provider/SDK failure into one of these so no
caller depends on boto3 types. Messages name the operation and a coarse
cause only: never keys' contents beyond the object key, never credentials,
endpoints or response bodies.
"""


class StorageError(Exception):
    """Base class. `retryable` tells a worker whether trying again can help."""

    retryable: bool = False


class StorageUnavailable(StorageError):
    """Timeout, connection failure, throttling or 5xx: transient."""

    retryable = True


class StorageNotFound(StorageError):
    """The object does not exist."""


class StorageIntegrityError(StorageError):
    """Bytes do not match the expected SHA-256 (corruption in transit or at rest)."""


class StoragePermissionDenied(StorageError):
    """Credentials missing, wrong or not allowed to do this."""


class StorageConfigError(StorageError):
    """Bucket missing or the adapter is configured wrongly. Not transient."""


class StorageObjectTooLarge(StorageError):
    """The object is larger than the caller's `max_bytes`."""


class StorageKeyError(StorageError, ValueError):
    """A key or prefix outside the allowed `orgs/<uuid>/raw/<uuid>` shapes."""
