"""One contract suite, run against every ObjectStore implementation.

* memory      : InMemoryObjectStore
* s3-fake     : S3ObjectStore over a boto3-shaped fake client (adapter logic)
* s3-real     : S3ObjectStore over a real S3-compatible server; only when
                STORAGE_TEST_ENDPOINT is set (CI starts SeaweedFS; locally:
                `docker compose up -d storage` and export the variables
                listed in docs/operations/README.md).
"""

import os
import time
import uuid

import pytest

from packages.storage import (
    InMemoryObjectStore,
    ObjectStore,
    S3ObjectStore,
    StorageIntegrityError,
    StorageKeyError,
    StorageNotFound,
    StorageObjectTooLarge,
    raw_document_key,
)
from packages.storage.testing import FakeS3Client
from packages.storage.verify import sha256_hex

_REAL = os.environ.get("STORAGE_TEST_ENDPOINT")
_PARAMS = ["memory", "s3-fake"] + (["s3-real"] if _REAL else [])


_real_ready = False


def _wait_for_real_server(admin: object, timeout_seconds: float = 90.0) -> None:
    """A freshly started container accepts connections before it serves S3
    (resets them), so the first call must be retried until it answers."""
    from botocore.exceptions import BotoCoreError, ClientError

    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            admin.list_buckets()  # type: ignore[attr-defined]
            return
        except ClientError:
            return  # the server answered (even with an error): it is up
        except BotoCoreError:
            if time.monotonic() > deadline:
                raise
            time.sleep(1.0)


def _real_store() -> S3ObjectStore:
    global _real_ready
    import boto3  # only when a real server is configured
    from botocore.config import Config
    from botocore.exceptions import ClientError

    endpoint = os.environ["STORAGE_TEST_ENDPOINT"]
    access = os.environ.get("STORAGE_TEST_ACCESS_KEY", "platform")
    secret = os.environ.get("STORAGE_TEST_SECRET_KEY", "platform123")
    bucket = os.environ.get("STORAGE_TEST_BUCKET", "wdp-test")
    store = S3ObjectStore.from_settings(
        bucket=bucket,
        region="us-east-1",
        access_key_id=access,
        secret_access_key=secret,
        endpoint_url=endpoint,
        force_path_style=True,
        provider="seaweedfs",
    )
    if not _real_ready:
        admin = boto3.client(
            "s3",
            endpoint_url=endpoint,
            aws_access_key_id=access,
            aws_secret_access_key=secret,
            region_name="us-east-1",
            config=Config(retries={"max_attempts": 1}, connect_timeout=3, read_timeout=10),
        )
        _wait_for_real_server(admin)
        try:
            admin.create_bucket(Bucket=bucket)
        except ClientError as exc:
            code = exc.response["Error"]["Code"]
            if code not in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
                raise
        _real_ready = True
    return store


@pytest.fixture(params=_PARAMS)
def store(request: pytest.FixtureRequest) -> ObjectStore:
    if request.param == "memory":
        return InMemoryObjectStore()
    elif request.param == "s3-fake":
        return S3ObjectStore(bucket="b", client=FakeS3Client())
    return _real_store()


def _key(org: uuid.UUID | None = None) -> str:
    return raw_document_key(org or uuid.uuid4(), uuid.uuid4())


async def test_put_get_round_trip_and_hash(store: ObjectStore) -> None:
    key, body = _key(), b"<html>h\xc3\xa9llo</html>" * 20
    info = await store.put_object(key, body, content_type="text/html")
    assert info.sha256_hex == sha256_hex(body)
    got = await store.get_object(key, max_bytes=10_000, expected_sha256_hex=sha256_hex(body))
    assert got.body == body
    assert got.info.content_length == len(body)
    assert got.info.sha256_hex == sha256_hex(body)


async def test_body_is_not_in_repr(store: ObjectStore) -> None:
    key = _key()
    await store.put_object(key, b"SECRET-PAGE-CONTENT")
    got = await store.get_object(key, max_bytes=1000)
    assert "SECRET-PAGE-CONTENT" not in repr(got)


async def test_put_with_wrong_hash_is_refused_and_stores_nothing(store: ObjectStore) -> None:
    key = _key()
    with pytest.raises(StorageIntegrityError):
        await store.put_object(key, b"abc", sha256_hex=sha256_hex(b"other"))
    with pytest.raises(StorageNotFound):
        await store.head_object(key)


async def test_same_key_can_be_written_twice(store: ObjectStore) -> None:
    key = _key()
    await store.put_object(key, b"same")
    await store.put_object(key, b"same")
    assert (await store.get_object(key, max_bytes=100)).body == b"same"


async def test_get_missing_is_not_found(store: ObjectStore) -> None:
    with pytest.raises(StorageNotFound):
        await store.get_object(_key(), max_bytes=100)


async def test_head_reports_length_without_reading(store: ObjectStore) -> None:
    key = _key()
    await store.put_object(key, b"12345", content_type="text/plain")
    info = await store.head_object(key)
    assert info.content_length == 5
    with pytest.raises(StorageNotFound):
        await store.head_object(_key())


async def test_get_refuses_objects_over_max_bytes(store: ObjectStore) -> None:
    key = _key()
    await store.put_object(key, b"x" * 50)
    with pytest.raises(StorageObjectTooLarge):
        await store.get_object(key, max_bytes=49)
    assert (await store.get_object(key, max_bytes=50)).info.content_length == 50


async def test_get_detects_a_hash_mismatch(store: ObjectStore) -> None:
    key = _key()
    await store.put_object(key, b"original")
    with pytest.raises(StorageIntegrityError):
        await store.get_object(key, max_bytes=100, expected_sha256_hex=sha256_hex(b"different"))


async def test_delete_is_idempotent(store: ObjectStore) -> None:
    key = _key()
    await store.put_object(key, b"x")
    await store.delete_object(key)
    await store.delete_object(key)
    with pytest.raises(StorageNotFound):
        await store.head_object(key)


async def test_list_is_prefix_scoped_bounded_and_paginated(store: ObjectStore) -> None:
    org, other = uuid.uuid4(), uuid.uuid4()
    mine = sorted(_key(org) for _ in range(5))
    for k in mine:
        await store.put_object(k, b"z")
    await store.put_object(_key(other), b"z")
    prefix = f"orgs/{org}/raw/"
    seen: list[str] = []
    token: str | None = None
    pages = 0
    while True:
        page = await store.list_objects(prefix, limit=2, continuation_token=token)
        assert len(page.objects) <= 2
        seen += [o.key for o in page.objects]
        pages += 1
        token = page.next_token
        if token is None:
            break
    assert seen == mine
    assert pages == 3


async def test_keys_and_prefixes_outside_the_allowed_shapes_are_refused(
    store: ObjectStore,
) -> None:
    for bad in ("", "../etc/passwd", "orgs/x/raw/y", f"orgs/{uuid.uuid4()}/raw/{uuid.uuid4()}/x"):
        with pytest.raises(StorageKeyError):
            await store.put_object(bad, b"x")
        with pytest.raises(StorageKeyError):
            await store.get_object(bad, max_bytes=10)
        with pytest.raises(StorageKeyError):
            await store.delete_object(bad)
    for bad_prefix in ("", "/", "orgs", "other/", f"orgs/{uuid.uuid4()}/secrets/"):
        with pytest.raises(StorageKeyError):
            await store.list_objects(bad_prefix)
