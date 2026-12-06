# ADR-017: Object storage backend

Status: accepted (Phase 8). Recommendations were approved by the
maintainer on 2026-12-06; the compatibility spike below ran on 2026-12-06.

## Context

Phase 8 keeps raw fetched documents in object storage. The `MINIO_*`
settings and the `minio` compose service predate this decision, and the
upstream MinIO community project is archived and AGPL-licensed.

## Decision

* **Interface, not a vendor.** `packages/storage` exposes a small S3-subset
  (`put_object`, `get_object`, `head_object`, `delete_object`,
  `list_objects`) implemented with boto3. Any S3-compatible service that
  passes the checks below can be used.
* **Production: AWS S3** (provider-neutral code; SSE-S3 or SSE-KMS plus TLS;
  a startup self-test refuses a production start that cannot show
  encryption).
* **Local and CI: SeaweedFS** (Apache-2.0), image pinned by digest.
* **Fallback:** Garage (AGPL, used only as a separate process, no SSE-S3).
* **Rejected:** MinIO (archived, AGPL, images withdrawn).

## Evidence (spike, `scripts/storage_spike.py`)

SeaweedFS image `chrislusf/seaweedfs@sha256:01e431db4f26c46be5c9a038e52931e7a067066b4d1fa3cbf08f720481f8466d`,
boto3/botocore 1.44.19, run locally by the maintainer: **17 PASS, 0 FAIL,
2 INFO**.

| Check | Result |
| --- | --- |
| create bucket, put/get round trip, 5 MB put+get (0.20 s) | PASS |
| put with `ChecksumSHA256`; a wrong checksum is rejected (`BadDigest` 400) | PASS |
| `head_object` reports length, content type and stored checksum | PASS |
| overwrite of the same key with the same bytes | PASS |
| `If-None-Match: *` on an existing key rejected (412) | PASS (optional; not relied upon) |
| `list_objects_v2` with prefix and continuation pagination | PASS |
| `delete_object` twice (idempotent); `head` afterwards is 404 | PASS |
| lifecycle expiration rule can be set and read | PASS (safety net only) |
| boto3 default checksum behaviour works against it | PASS (adapter still pins `when_required`) |
| anonymous GET refused (403); wrong secret refused (`SignatureDoesNotMatch`) | PASS |
| SSE-S3 (`AES256`) header on put | INFO: rejected with 500 |

## Consequences

* Encryption at rest is **not verifiable locally**: SeaweedFS rejects the
  SSE-S3 header. Dev and CI run with `STORAGE_ENCRYPTION=none` (explicit);
  production requires `sse-s3` or `sse-kms` and the self-test. Encryption on
  AWS S3 itself is UNVERIFIED until a real bucket is tested.
* The adapter must verify SHA-256 itself on read; it must not depend on
  provider behaviour beyond the rows above.
* Behaviour of AWS S3, Garage and Ceph was not tested here (UNVERIFIED);
  `scripts/storage_spike.py --no-container --endpoint ...` runs the same
  checks against them.
* Pin the SeaweedFS image digest in `docker-compose.yml` and CI.
