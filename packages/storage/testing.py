"""Test doubles for the S3 adapter (no network, no boto3). Tests only.

A boto3-shaped fake S3 client for adapter tests.

Implements exactly the five client methods the adapter calls, with the
provider behaviours the compatibility spike observed (ADR-017): a wrong
SHA-256 is rejected with BadDigest/400, a missing key is NoSuchKey/404 on
get and a bare "404" on head, delete is idempotent, listing paginates.
"""

import base64
import hashlib
import io
from typing import Any


class FakeClientError(Exception):
    """Same `.response` shape as botocore.exceptions.ClientError."""

    def __init__(self, code: str, status: int) -> None:
        super().__init__(f"{code} {status}")
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}


class _Body(io.BytesIO):
    pass


class FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.put_kwargs: list[dict[str, Any]] = []
        self.fail_next: list[Exception] = []
        self.lie_content_length: int | None = None

    def _maybe_fail(self) -> None:
        if self.fail_next:
            raise self.fail_next.pop(0)

    def put_object(self, **kw: Any) -> dict[str, Any]:
        self._maybe_fail()
        self.put_kwargs.append(kw)
        body: bytes = kw["Body"]
        want = kw.get("ChecksumSHA256")
        if want is not None and want != base64.b64encode(hashlib.sha256(body).digest()).decode():
            raise FakeClientError("BadDigest", 400)
        self.objects[kw["Key"]] = {
            "body": body,
            "type": kw.get("ContentType"),
            "checksum": want,
        }
        return {}

    def get_object(self, **kw: Any) -> dict[str, Any]:
        self._maybe_fail()
        item = self.objects.get(kw["Key"])
        if item is None:
            raise FakeClientError("NoSuchKey", 404)
        length = (
            self.lie_content_length if self.lie_content_length is not None else len(item["body"])
        )
        return {"Body": _Body(item["body"]), "ContentLength": length, "ContentType": item["type"]}

    def head_object(self, **kw: Any) -> dict[str, Any]:
        self._maybe_fail()
        item = self.objects.get(kw["Key"])
        if item is None:
            raise FakeClientError("404", 404)
        out: dict[str, Any] = {"ContentLength": len(item["body"]), "ContentType": item["type"]}
        if item["checksum"]:
            out["ChecksumSHA256"] = item["checksum"]
        return out

    def delete_object(self, **kw: Any) -> dict[str, Any]:
        self._maybe_fail()
        self.objects.pop(kw["Key"], None)
        return {}

    def list_objects_v2(self, **kw: Any) -> dict[str, Any]:
        self._maybe_fail()
        prefix = kw.get("Prefix", "")
        after = kw.get("ContinuationToken")
        keys = [
            k for k in sorted(self.objects) if k.startswith(prefix) and (not after or k > after)
        ]
        limit = kw["MaxKeys"]
        page = keys[:limit]
        truncated = len(keys) > limit
        out: dict[str, Any] = {
            "Contents": [{"Key": k, "Size": len(self.objects[k]["body"])} for k in page],
            "IsTruncated": truncated,
        }
        if truncated:
            out["NextContinuationToken"] = page[-1]
        return out
