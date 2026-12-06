"""S3ObjectStore behaviour that only the adapter has (fake boto-shaped client)."""

import uuid

import pytest

from packages.storage import (
    S3ObjectStore,
    StorageConfigError,
    StorageError,
    StorageNotFound,
    StorageObjectTooLarge,
    StoragePermissionDenied,
    StorageUnavailable,
    raw_document_key,
)
from packages.storage.s3 import translate_error
from packages.storage.testing import FakeClientError, FakeS3Client
from packages.storage.verify import hex_from_b64, sha256_b64, sha256_hex


def _key() -> str:
    return raw_document_key(uuid.uuid4(), uuid.uuid4())


async def test_upload_sends_the_sha256_and_content_type() -> None:
    client = FakeS3Client()
    store = S3ObjectStore(bucket="b", client=client)
    await store.put_object(_key(), b"abc", content_type="text/html")
    sent = client.put_kwargs[0]
    assert sent["ChecksumAlgorithm"] == "SHA256"
    assert sent["ChecksumSHA256"] == sha256_b64(sha256_hex(b"abc"))
    assert sent["ContentType"] == "text/html"
    assert "ServerSideEncryption" not in sent


@pytest.mark.parametrize(
    ("mode", "kms", "expected"),
    [
        ("sse-s3", None, {"ServerSideEncryption": "AES256"}),
        ("sse-kms", None, {"ServerSideEncryption": "aws:kms"}),
        ("sse-kms", "key-1", {"ServerSideEncryption": "aws:kms", "SSEKMSKeyId": "key-1"}),
    ],
)
async def test_encryption_is_requested_on_every_upload(
    mode: str, kms: str | None, expected: dict[str, str]
) -> None:
    client = FakeS3Client()
    store = S3ObjectStore(bucket="b", client=client, encryption=mode, kms_key_id=kms)  # type: ignore[arg-type]
    await store.put_object(_key(), b"x")
    sent = client.put_kwargs[0]
    assert {k: sent[k] for k in expected} == expected


def test_invalid_encryption_configuration_is_refused() -> None:
    with pytest.raises(StorageConfigError):
        S3ObjectStore(bucket="b", client=FakeS3Client(), encryption="rot13")  # type: ignore[arg-type]
    with pytest.raises(StorageConfigError):
        S3ObjectStore(bucket="b", client=FakeS3Client(), kms_key_id="k")


async def test_head_returns_the_provider_checksum_as_hex() -> None:
    client = FakeS3Client()
    store = S3ObjectStore(bucket="b", client=client)
    key = _key()
    await store.put_object(key, b"hello")
    assert (await store.head_object(key)).sha256_hex == sha256_hex(b"hello")


async def test_a_declared_length_over_the_cap_is_refused_before_reading() -> None:
    client = FakeS3Client()
    store = S3ObjectStore(bucket="b", client=client)
    key = _key()
    await store.put_object(key, b"tiny")
    client.lie_content_length = 10_000_000
    with pytest.raises(StorageObjectTooLarge):
        await store.get_object(key, max_bytes=100)


async def test_transient_provider_errors_are_retryable_storage_errors() -> None:
    client = FakeS3Client()
    store = S3ObjectStore(bucket="b", client=client)
    client.fail_next.append(FakeClientError("SlowDown", 503))
    with pytest.raises(StorageUnavailable) as info:
        await store.put_object(_key(), b"x")
    assert info.value.retryable is True


async def test_a_missing_bucket_is_a_config_error_and_not_retryable() -> None:
    client = FakeS3Client()
    store = S3ObjectStore(bucket="b", client=client)
    client.fail_next.append(FakeClientError("NoSuchBucket", 404))
    with pytest.raises(StorageConfigError) as info:
        await store.put_object(_key(), b"x")
    assert info.value.retryable is False


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (FakeClientError("AccessDenied", 403), StoragePermissionDenied),
        (FakeClientError("SignatureDoesNotMatch", 403), StoragePermissionDenied),
        (FakeClientError("InternalError", 500), StorageUnavailable),
        (FakeClientError("Whatever", 429), StorageUnavailable),
        (FakeClientError("NoSuchKey", 404), StorageNotFound),
        (TimeoutError("boom"), StorageUnavailable),
        (ConnectionRefusedError("boom"), StorageUnavailable),
        (FakeClientError("MalformedXML", 400), StorageError),
        (ValueError("secret-token-abc"), StorageError),
    ],
)
def test_error_translation(exc: Exception, expected: type[StorageError]) -> None:
    translated = translate_error(exc, "op")
    assert type(translated) is expected or (
        expected is StorageError and type(translated) is StorageError
    )
    assert "secret-token-abc" not in str(translated)


def test_b64_helpers_round_trip_and_reject_garbage() -> None:
    digest = sha256_hex(b"x")
    assert hex_from_b64(sha256_b64(digest)) == digest
    assert hex_from_b64("not base64!!") is None
