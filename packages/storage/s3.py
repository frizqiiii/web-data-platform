"""S3-compatible adapter on boto3 (Phase 8, ADR-017).

boto3 is synchronous, so every call runs in a worker thread
(`asyncio.to_thread`); the event loop is never blocked. boto3 itself is
imported only in `S3ObjectStore.from_settings`, and tests can inject any
object with the same five client methods.

Behaviour pinned by the compatibility spike (scripts/storage_spike.py):

* uploads carry `ChecksumSHA256`; the provider rejects a wrong digest;
* the client uses `when_required` checksum calculation so it does not
  depend on provider support for newer default checksums;
* reads are verified against the platform's own SHA-256, not the
  provider's;
* server-side encryption is requested per upload (`sse-s3` / `sse-kms`);
  `none` is for dev/CI only (ADR-017).
"""

import asyncio
from collections.abc import Callable
from typing import Any, Literal, TypeVar

from packages.storage.errors import (
    StorageConfigError,
    StorageError,
    StorageIntegrityError,
    StorageNotFound,
    StorageObjectTooLarge,
    StoragePermissionDenied,
    StorageUnavailable,
)
from packages.storage.keys import validate_object_key, validate_prefix
from packages.storage.models import ListedObject, ListPage, ObjectInfo, StoredObject
from packages.storage.verify import check_read, hex_from_b64, sha256_b64
from packages.storage.verify import sha256_hex as compute_sha256

Encryption = Literal["none", "sse-s3", "sse-kms"]
T = TypeVar("T")

MAX_LIST_LIMIT = 1000

_NOT_FOUND_CODES = {"NoSuchKey", "NotFound", "404"}
_INTEGRITY_CODES = {"BadDigest", "InvalidDigest", "XAmzContentSHA256Mismatch"}
_DENIED_CODES = {
    "AccessDenied",
    "InvalidAccessKeyId",
    "SignatureDoesNotMatch",
    "ExpiredToken",
    "AllAccessDisabled",
}
_TRANSIENT_CODES = {
    "SlowDown",
    "RequestTimeout",
    "ServiceUnavailable",
    "Throttling",
    "ThrottlingException",
    "InternalError",
}


def translate_error(exc: BaseException, operation: str) -> StorageError:
    """Map an SDK/OS exception to a StorageError. Never includes the raw message."""
    if isinstance(exc, StorageError):
        return exc
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = str(response.get("Error", {}).get("Code", ""))
        status = int(response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0) or 0)
        if code == "NoSuchBucket":
            return StorageConfigError(f"{operation}: bucket does not exist")
        if code in _NOT_FOUND_CODES or status == 404:
            return StorageNotFound(f"{operation}: object not found")
        if code in _INTEGRITY_CODES:
            return StorageIntegrityError(f"{operation}: provider rejected the checksum")
        if code in _DENIED_CODES or status in (401, 403):
            return StoragePermissionDenied(f"{operation}: access denied")
        if code in _TRANSIENT_CODES or status >= 500 or status == 429:
            return StorageUnavailable(f"{operation}: provider unavailable ({code or status})")
        return StorageError(f"{operation}: provider error ({code or status})")
    module = type(exc).__module__
    if module.startswith(("botocore", "urllib3")) or isinstance(exc, OSError):
        # Includes TimeoutError, ConnectionError and botocore connect/read errors.
        return StorageUnavailable(f"{operation}: storage unreachable ({type(exc).__name__})")
    return StorageError(f"{operation}: unexpected {type(exc).__name__}")


class S3ObjectStore:
    def __init__(
        self,
        *,
        bucket: str,
        client: Any,
        encryption: Encryption = "none",
        kms_key_id: str | None = None,
        provider: str = "s3",
    ) -> None:
        if encryption not in ("none", "sse-s3", "sse-kms"):
            raise StorageConfigError("unknown encryption mode")
        if kms_key_id and encryption != "sse-kms":
            raise StorageConfigError("kms_key_id requires encryption='sse-kms'")
        self.bucket = bucket
        self.provider = provider
        self._client = client
        self._encryption = encryption
        self._kms_key_id = kms_key_id

    @classmethod
    def from_settings(
        cls,
        *,
        bucket: str,
        region: str,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        endpoint_url: str | None = None,
        force_path_style: bool = False,
        encryption: Encryption = "none",
        kms_key_id: str | None = None,
        provider: str = "s3",
    ) -> "S3ObjectStore":
        import boto3
        from botocore.config import Config

        config = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path" if force_path_style else "auto"},
            retries={"max_attempts": 3, "mode": "standard"},
            connect_timeout=5,
            read_timeout=30,
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        )
        # Without static keys boto3 falls back to its default chain (IAM role,
        # environment, profile): the production path on AWS.
        keys: dict[str, str] = {}
        if access_key_id and secret_access_key:
            keys = {
                "aws_access_key_id": access_key_id,
                "aws_secret_access_key": secret_access_key,
            }
        client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=region,
            config=config,
            **keys,
        )
        return cls(
            bucket=bucket,
            client=client,
            encryption=encryption,
            kms_key_id=kms_key_id,
            provider=provider,
        )

    # -- helpers ----------------------------------------------------------
    async def _run(self, operation: str, fn: Callable[[], T]) -> T:
        try:
            return await asyncio.to_thread(fn)
        except StorageError:
            raise
        except Exception as exc:
            raise translate_error(exc, operation) from exc

    def _encryption_args(self) -> dict[str, str]:
        if self._encryption == "sse-s3":
            return {"ServerSideEncryption": "AES256"}
        if self._encryption == "sse-kms":
            args = {"ServerSideEncryption": "aws:kms"}
            if self._kms_key_id:
                args["SSEKMSKeyId"] = self._kms_key_id
            return args
        return {}

    # -- ObjectStore ------------------------------------------------------
    async def put_object(
        self,
        key: str,
        body: bytes,
        *,
        content_type: str | None = None,
        sha256_hex: str | None = None,
    ) -> ObjectInfo:
        validate_object_key(key)
        digest = compute_sha256(body)
        if sha256_hex is not None and sha256_hex.lower() != digest:
            raise StorageIntegrityError("upload does not match the supplied SHA-256")
        args: dict[str, Any] = {
            "Bucket": self.bucket,
            "Key": key,
            "Body": bytes(body),
            "ChecksumAlgorithm": "SHA256",
            "ChecksumSHA256": sha256_b64(digest),
            **self._encryption_args(),
        }
        if content_type:
            args["ContentType"] = content_type
        await self._run("put", lambda: self._client.put_object(**args))
        return ObjectInfo(key, len(body), content_type, digest)

    async def get_object(
        self,
        key: str,
        *,
        max_bytes: int,
        expected_sha256_hex: str | None = None,
    ) -> StoredObject:
        validate_object_key(key)

        def read() -> tuple[bytes, str | None]:
            response = self._client.get_object(Bucket=self.bucket, Key=key)
            stream = response["Body"]
            try:
                declared = response.get("ContentLength")
                if isinstance(declared, int) and declared > max_bytes:
                    raise StorageObjectTooLarge(f"object exceeds {max_bytes} bytes")
                data = stream.read(max_bytes + 1)
            finally:
                stream.close()
            return data, response.get("ContentType")

        data, content_type = await self._run("get", read)
        actual = check_read(data, max_bytes=max_bytes, expected_sha256_hex=expected_sha256_hex)
        return StoredObject(ObjectInfo(key, len(data), content_type, actual), data)

    async def head_object(self, key: str) -> ObjectInfo:
        validate_object_key(key)
        response = await self._run(
            "head",
            lambda: self._client.head_object(Bucket=self.bucket, Key=key, ChecksumMode="ENABLED"),
        )
        reported = response.get("ChecksumSHA256")
        return ObjectInfo(
            key,
            int(response.get("ContentLength", 0)),
            response.get("ContentType"),
            hex_from_b64(reported) if isinstance(reported, str) else None,
        )

    async def delete_object(self, key: str) -> None:
        validate_object_key(key)
        try:
            await self._run(
                "delete", lambda: self._client.delete_object(Bucket=self.bucket, Key=key)
            )
        except StorageNotFound:
            return  # idempotent

    async def list_objects(
        self,
        prefix: str,
        *,
        limit: int = 1000,
        continuation_token: str | None = None,
    ) -> ListPage:
        validate_prefix(prefix)
        args: dict[str, Any] = {
            "Bucket": self.bucket,
            "Prefix": prefix,
            "MaxKeys": max(1, min(limit, MAX_LIST_LIMIT)),
        }
        if continuation_token:
            args["ContinuationToken"] = continuation_token
        response = await self._run("list", lambda: self._client.list_objects_v2(**args))
        objects = tuple(
            ListedObject(str(item["Key"]), int(item.get("Size", 0)))
            for item in response.get("Contents", [])
        )
        token = response.get("NextContinuationToken") if response.get("IsTruncated") else None
        return ListPage(objects, str(token) if token else None)
